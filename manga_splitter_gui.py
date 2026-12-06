from __future__ import annotations

import json
import re
import shutil
import tempfile
import threading
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from PIL import Image, ImageOps, ImageTk

try:
    import pytesseract  # type: ignore

    HAS_TESSERACT = True
except ImportError:
    pytesseract = None
    HAS_TESSERACT = False

SUPPORTED_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
DEFAULT_SETTINGS_PATH = Path(__file__).resolve().with_name("manga_splitter_settings.json")
FRONT_UNSPLIT_CHOICES = [0, 1, 2, 3, 4, 5]


def natural_sort_key(path_str: str) -> List[object]:
    """파일명 내 숫자를 자연스러운 순서(1, 2, 10)로 정렬하기 위한 키를 생성합니다."""
    parts = re.split(r"(\d+)", path_str.lower())
    return [int(part) if part.isdigit() else part for part in parts]


def default_output_zip_for(input_zip: Path) -> Path:
    """원본 ZIP 경로에 대응하는 기본 분할 ZIP 경로를 반환합니다."""
    return input_zip.with_name(f"{input_zip.stem}_split.zip")


@dataclass(frozen=True)
class SplitConfig:
    """만화 2면 분할 및 자동 판별 설정."""

    reading_order_mode: str = "auto"  # "auto", "rtl", "ltr"
    default_order_on_auto_fallback: str = "rtl"  # 자동 판별 불확실 시 기본 순서
    spread_aspect_ratio_threshold: float = 1.15  # w/h가 이 값 이상이면 2면 스프레드로 판별
    split_ratio: float = 0.50  # 2면 분할 기준 비율 (0.10 ~ 0.90)
    unsplit_front_pages: int = 0  # 각 ZIP 앞쪽에서 분할하지 않을 장 수 (0 ~ 5)
    trim_outer_margins: bool = True  # 외곽 불필요한 단색 여백 자동 트림 여부
    margin_threshold: int = 245  # 여백 판별 밝기 임계값 (0~255)
    output_format: str = "PNG"  # "PNG" 또는 "JPG"
    jpeg_quality: int = 95

    def validated(self) -> "SplitConfig":
        order = self.reading_order_mode if self.reading_order_mode in ("auto", "rtl", "ltr") else "auto"
        fallback = self.default_order_on_auto_fallback if self.default_order_on_auto_fallback in ("rtl", "ltr") else "rtl"
        ratio = max(0.10, min(0.90, float(self.split_ratio)))
        aspect = max(0.50, min(3.00, float(self.spread_aspect_ratio_threshold)))
        front_unsplit = max(0, min(5, int(self.unsplit_front_pages)))
        fmt = self.output_format.upper() if self.output_format.upper() in ("PNG", "JPG") else "PNG"
        thresh = max(0, min(255, int(self.margin_threshold)))
        quality = max(1, min(100, int(self.jpeg_quality)))
        return SplitConfig(
            reading_order_mode=order,
            default_order_on_auto_fallback=fallback,
            spread_aspect_ratio_threshold=aspect,
            split_ratio=ratio,
            unsplit_front_pages=front_unsplit,
            trim_outer_margins=bool(self.trim_outer_margins),
            margin_threshold=thresh,
            output_format=fmt,
            jpeg_quality=quality,
        )


@dataclass
class PreviewItem:
    """미리보기용 원본 1장에 대한 분할/판별 결과."""

    source_name: str
    is_single_page: bool
    detected_order: str  # "rtl", "ltr", 또는 "single"
    detection_reason: str
    pages: List[Image.Image]  # 단일면이면 길이 1, 2면이면 길이 2
    original_size: Tuple[int, int]
    crop_box_on_original: Tuple[int, int, int, int]


class SettingsStore:
    """JSON 파일 기반 설정 저장 및 로드."""

    def __init__(self, settings_path: Path = DEFAULT_SETTINGS_PATH) -> None:
        self.settings_path = settings_path

    def load(self) -> Dict[str, Any]:
        if not self.settings_path.exists() or not self.settings_path.is_file():
            return {}
        try:
            with self.settings_path.open("r", encoding="utf-8") as fp:
                data = json.load(fp)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def save(self, payload: Dict[str, Any]) -> None:
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        with self.settings_path.open("w", encoding="utf-8") as fp:
            json.dump(payload, fp, ensure_ascii=False, indent=2)


class MarginCropper:
    """이미지 외곽의 밝은 여백을 제외한 실제 콘텐츠 영역을 추출합니다."""

    def __init__(self, margin_threshold: int = 245) -> None:
        self.margin_threshold = margin_threshold

    def find_content_bbox(self, img: Image.Image) -> Tuple[int, int, int, int]:
        gray = img.convert("L")
        w, h = gray.size
        pixels = gray.load()
        thresh = self.margin_threshold

        step_y = max(1, h // 200)
        step_x = max(1, w // 200)

        left = 0
        while left < w and all(pixels[left, y] >= thresh for y in range(0, h, step_y)):
            left += 1

        right = w
        while right > left and all(pixels[right - 1, y] >= thresh for y in range(0, h, step_y)):
            right -= 1

        top = 0
        while top < h and all(pixels[x, top] >= thresh for x in range(0, w, step_x)):
            top += 1

        bottom = h
        while bottom > top and all(pixels[x, bottom - 1] >= thresh for x in range(0, w, step_x)):
            bottom -= 1

        pad_x = max(2, int((right - left) * 0.005))
        pad_y = max(2, int((bottom - top) * 0.005))
        left = max(0, left - pad_x)
        right = min(w, right + pad_x)
        top = max(0, top - pad_y)
        bottom = min(h, bottom + pad_y)

        if right - left < 20 or bottom - top < 20:
            return (0, 0, w, h)
        return (left, top, right, bottom)


class SpreadDetector:
    """단일면(표지 등) 여부와 2면 읽기 순서(RTL/LTR)를 자동 판별합니다."""

    def __init__(self, config: SplitConfig) -> None:
        self.config = config

    def is_single_page(self, content_w: int, content_h: int) -> Tuple[bool, str]:
        if content_h <= 0:
            return True, "높이 정보 없음 → 단일면 처리"
        ratio = content_w / content_h
        if ratio < self.config.spread_aspect_ratio_threshold:
            return (
                True,
                f"단일면(표지/1면) 판별 (가로/세로 비율 {ratio:.2f} < {self.config.spread_aspect_ratio_threshold:.2f})",
            )
        return (
            False,
            f"2면 스프레드 판별 (가로/세로 비율 {ratio:.2f} >= {self.config.spread_aspect_ratio_threshold:.2f})",
        )

    def detect_reading_order(self, content_img: Image.Image) -> Tuple[str, str]:
        """페이지 번호(OCR 지원 시) 또는 하단 코너 특징으로 RTL/LTR을 판별합니다."""
        if self.config.reading_order_mode in ("rtl", "ltr"):
            mode_label = "오른쪽→왼쪽(RTL)" if self.config.reading_order_mode == "rtl" else "왼쪽→오른쪽(LTR)"
            return self.config.reading_order_mode, f"수동 선택({mode_label})"

        w, h = content_img.size
        corner_w = max(40, int(w * 0.14))
        corner_h = max(35, int(h * 0.09))
        left_bottom = content_img.crop((0, max(0, h - corner_h), min(w, corner_w), h))
        right_bottom = content_img.crop((max(0, w - corner_w), max(0, h - corner_h), w, h))

        if HAS_TESSERACT and pytesseract is not None:
            left_num = self._extract_page_number(left_bottom)
            right_num = self._extract_page_number(right_bottom)
            if left_num is not None and right_num is not None and left_num != right_num:
                if right_num > left_num:
                    return "rtl", f"자동 판별: 우측 하단 번호({right_num}) > 좌측 하단({left_num}) → RTL"
                return "ltr", f"자동 판별: 좌측 하단 번호({left_num}) > 우측 하단({right_num}) → LTR"
            if right_num is not None and left_num is None:
                return "rtl", f"자동 판별: 우측 하단 페이지 번호({right_num}) 감지 → RTL"
            if left_num is not None and right_num is None:
                return "ltr", f"자동 판별: 좌측 하단 페이지 번호({left_num}) 감지 → LTR"

        left_ink = self._ink_ratio(left_bottom)
        right_ink = self._ink_ratio(right_bottom)
        if abs(right_ink - left_ink) > 0.015:
            if right_ink > left_ink:
                return "rtl", f"자동 판별(하단 여백 특징): 우측({right_ink:.1%}) > 좌측({left_ink:.1%}) → RTL"
            return "ltr", f"자동 판별(하단 여백 특징): 좌측({left_ink:.1%}) > 우측({right_ink:.1%}) → LTR"

        fallback = self.config.default_order_on_auto_fallback
        fb_label = "RTL" if fallback == "rtl" else "LTR"
        return fallback, f"자동 판별 불확실 → 기본값({fb_label}) 적용"

    @staticmethod
    def _extract_page_number(crop_img: Image.Image) -> Optional[int]:
        try:
            gray = crop_img.convert("L")
            gray = ImageOps.autocontrast(gray)
            upscaled = gray.resize((gray.width * 3, gray.height * 3), Image.Resampling.BICUBIC)
            text = pytesseract.image_to_string(
                upscaled,
                config="--psm 7 -c tessedit_char_whitelist=0123456789",
            )
            digits = re.findall(r"\d+", text)
            if not digits:
                return None
            return int(digits[-1])
        except Exception:
            return None

    @staticmethod
    def _ink_ratio(crop_img: Image.Image) -> float:
        gray = crop_img.convert("L")
        hist = gray.histogram()
        dark_pixels = sum(hist[:180])
        total_pixels = max(1, gray.width * gray.height)
        return dark_pixels / total_pixels


class MangaPageProcessor:
    """설정에 따라 단일면 유지 또는 2면 분할을 수행합니다."""

    def __init__(self, config: SplitConfig) -> None:
        self.config = config.validated()
        self.cropper = MarginCropper(margin_threshold=self.config.margin_threshold)
        self.detector = SpreadDetector(self.config)

    def process_image(
        self,
        img: Image.Image,
        source_name: str = "",
        force_single_page: bool = False,
    ) -> PreviewItem:
        rgb = img.convert("RGB")
        orig_size = rgb.size

        if self.config.trim_outer_margins:
            left, top, right, bottom = self.cropper.find_content_bbox(rgb)
        else:
            left, top, right, bottom = 0, 0, rgb.width, rgb.height

        content_img = rgb.crop((left, top, right, bottom))
        content_w, content_h = content_img.size

        if force_single_page:
            return PreviewItem(
                source_name=source_name,
                is_single_page=True,
                detected_order="single",
                detection_reason=f"옵션 지정(앞쪽 {self.config.unsplit_front_pages}장 분할 안 함) → 단일면 유지",
                pages=[content_img],
                original_size=orig_size,
                crop_box_on_original=(left, top, right, bottom),
            )

        single, single_reason = self.detector.is_single_page(content_w, content_h)
        if single:
            return PreviewItem(
                source_name=source_name,
                is_single_page=True,
                detected_order="single",
                detection_reason=single_reason,
                pages=[content_img],
                original_size=orig_size,
                crop_box_on_original=(left, top, right, bottom),
            )

        order, order_reason = self.detector.detect_reading_order(content_img)
        rel_x = int(content_w * self.config.split_ratio)
        rel_x = max(1, min(content_w - 1, rel_x))

        left_page = content_img.crop((0, 0, rel_x, content_h))
        right_page = content_img.crop((rel_x, 0, content_w, content_h))
        content_img.close()

        if order == "rtl":
            pages = [right_page, left_page]
        else:
            pages = [left_page, right_page]

        return PreviewItem(
            source_name=source_name,
            is_single_page=False,
            detected_order=order,
            detection_reason=f"{single_reason} / {order_reason}",
            pages=pages,
            original_size=orig_size,
            crop_box_on_original=(left, top, right, bottom),
        )


class ZipArchiveRepository:
    """ZIP 파일 입출력 및 자연 정렬 기반 순차 압축을 담당합니다."""

    @staticmethod
    def list_image_members(zip_path: Path) -> List[str]:
        if not zip_path.exists() or not zip_path.is_file():
            raise FileNotFoundError(f"ZIP 파일을 찾을 수 없습니다: {zip_path}")

        with zipfile.ZipFile(zip_path, "r") as zf:
            names = [
                info.filename
                for info in zf.infolist()
                if not info.is_dir()
                and not Path(info.filename).name.startswith("._")
                and Path(info.filename).suffix.lower() in SUPPORTED_IMAGE_EXTS
            ]
        return sorted(names, key=natural_sort_key)

    @staticmethod
    def load_images_from_zip(zip_path: Path, member_names: Iterable[str]) -> List[Tuple[str, Image.Image]]:
        loaded: List[Tuple[str, Image.Image]] = []
        with zipfile.ZipFile(zip_path, "r") as zf:
            for name in member_names:
                with zf.open(name) as fp:
                    with Image.open(fp) as im:
                        loaded.append((name, im.copy()))
        return loaded

    @staticmethod
    def build_zip_from_folder(images_dir: Path, output_zip_path: Path) -> None:
        output_zip_path.parent.mkdir(parents=True, exist_ok=True)
        files = sorted(
            [p for p in images_dir.iterdir() if p.is_file()],
            key=lambda p: natural_sort_key(p.name),
        )
        with zipfile.ZipFile(output_zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for file_path in files:
                zf.write(file_path, arcname=file_path.name)


class MangaSplitterApp(tk.Tk):
    """다중 ZIP 입력, 설정 저장, 수치 직접 입력, 앞쪽 5장 미리보기 및 일괄 압축 GUI."""

    PREVIEW_LIMIT = 5

    def __init__(self, settings_store: Optional[SettingsStore] = None) -> None:
        super().__init__()
        self.title("만화 페이지 분할 & ZIP 압축기 (다중 ZIP · 자동판별 · 설정저장)")
        self.geometry("1200x880")
        self.minsize(1020, 740)

        self.settings_store = settings_store or SettingsStore()
        saved = self.settings_store.load()

        # 기존 설정 파일에 skip_first_two_pages_split만 있는 경우도 호환 처리
        legacy_unsplit = 2 if saved.get("skip_first_two_pages_split") else 0
        raw_unsplit = saved.get("unsplit_front_pages", legacy_unsplit)

        initial_config = SplitConfig(
            reading_order_mode=str(saved.get("reading_order_mode", "auto")),
            default_order_on_auto_fallback=str(saved.get("default_order_on_auto_fallback", "rtl")),
            spread_aspect_ratio_threshold=float(saved.get("spread_aspect_ratio_threshold", 1.15)),
            split_ratio=float(saved.get("split_ratio", 0.50)),
            unsplit_front_pages=int(raw_unsplit),
            trim_outer_margins=bool(saved.get("trim_outer_margins", True)),
            margin_threshold=int(saved.get("margin_threshold", 245)),
            output_format=str(saved.get("output_format", "PNG")),
            jpeg_quality=int(saved.get("jpeg_quality", 95)),
        ).validated()

        self.zip_files: List[Path] = [
            Path(p) for p in saved.get("zip_files", []) if isinstance(p, str) and Path(p).is_file()
        ]
        self.output_dir_var = tk.StringVar(value=str(saved.get("output_dir", "")))
        self.reading_order_var = tk.StringVar(value=initial_config.reading_order_mode)
        self.aspect_threshold_var = tk.DoubleVar(value=initial_config.spread_aspect_ratio_threshold)
        self.aspect_entry_var = tk.StringVar(value=f"{initial_config.spread_aspect_ratio_threshold:.2f}")
        self.split_ratio_var = tk.DoubleVar(value=initial_config.split_ratio)
        self.split_entry_var = tk.StringVar(value=f"{initial_config.split_ratio:.3f}")
        self.unsplit_front_var = tk.StringVar(value=str(initial_config.unsplit_front_pages))
        self.trim_margins_var = tk.BooleanVar(value=initial_config.trim_outer_margins)
        self.output_format_var = tk.StringVar(value=initial_config.output_format)

        ocr_note = "OCR 활성화됨" if HAS_TESSERACT else "OCR 미설치(시각특징/기본값 폴백)"
        self.status_var = tk.StringVar(
            value=f"ZIP 파일을 추가하고 [앞쪽 5장 미리보기]를 눌러주세요. ({ocr_note} | 설정 자동 저장)"
        )

        self._preview_photo_refs: List[ImageTk.PhotoImage] = []
        self._is_busy = False
        self._syncing_controls = False

        self._build_ui()
        self._refresh_zip_listbox()
        self._attach_auto_save_traces()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_ui(self) -> None:
        pad = {"padx": 10, "pady": 6}

        # 1. 다중 입력 ZIP 및 출력 폴더 설정
        io_frame = ttk.LabelFrame(self, text="1. 다중 ZIP 입력 및 출력 설정")
        io_frame.pack(fill="x", **pad)

        list_container = ttk.Frame(io_frame)
        list_container.grid(row=0, column=0, columnspan=2, sticky="ew", padx=6, pady=6)

        self.zip_listbox = tk.Listbox(list_container, height=4, selectmode=tk.EXTENDED)
        list_scroll = ttk.Scrollbar(list_container, orient="vertical", command=self.zip_listbox.yview)
        self.zip_listbox.configure(yscrollcommand=list_scroll.set)
        self.zip_listbox.pack(side="left", fill="both", expand=True)
        list_scroll.pack(side="right", fill="y")

        btn_col = ttk.Frame(io_frame)
        btn_col.grid(row=0, column=2, sticky="ns", padx=6, pady=6)
        ttk.Button(btn_col, text="ZIP 파일 추가...", command=self._add_zip_files).pack(fill="x", pady=(0, 4))
        ttk.Button(btn_col, text="선택 제거", command=self._remove_selected_zips).pack(fill="x", pady=4)
        ttk.Button(btn_col, text="목록 비우기", command=self._clear_zip_list).pack(fill="x", pady=(4, 0))

        ttk.Label(io_frame, text="출력 폴더(선택):").grid(row=1, column=0, sticky="w", padx=6, pady=6)
        ttk.Entry(io_frame, textvariable=self.output_dir_var).grid(row=1, column=1, sticky="ew", padx=6, pady=6)
        ttk.Button(io_frame, text="폴더 선택", command=self._browse_output_dir).grid(row=1, column=2, padx=6, pady=6)
        ttk.Label(
            io_frame,
            text="※ 출력 폴더를 비워두면 각 원본 ZIP과 같은 위치에 '<원본명>_split.zip'으로 저장됩니다.",
        ).grid(row=2, column=0, columnspan=3, sticky="w", padx=6, pady=(0, 6))

        io_frame.columnconfigure(1, weight=1)

        # 2. 판별/분할 옵션 및 수치 입력
        opt_frame = ttk.LabelFrame(self, text="2. 분할·자동판별 옵션 및 작업 실행")
        opt_frame.pack(fill="x", **pad)

        ttk.Label(opt_frame, text="읽기 순서:").grid(row=0, column=0, sticky="w", padx=6, pady=6)
        order_box = ttk.Frame(opt_frame)
        order_box.grid(row=0, column=1, columnspan=2, sticky="w", padx=4)
        ttk.Radiobutton(order_box, text="자동 판별", variable=self.reading_order_var, value="auto").pack(
            side="left", padx=4
        )
        ttk.Radiobutton(order_box, text="오른쪽→왼쪽(RTL)", variable=self.reading_order_var, value="rtl").pack(
            side="left", padx=4
        )
        ttk.Radiobutton(order_box, text="왼쪽→오른쪽(LTR)", variable=self.reading_order_var, value="ltr").pack(
            side="left", padx=4
        )

        unsplit_box = ttk.Frame(opt_frame)
        unsplit_box.grid(row=0, column=3, sticky="w", padx=10)
        ttk.Label(unsplit_box, text="앞쪽 분할 안 함 장수:").pack(side="left", padx=(0, 4))
        self.unsplit_combo = ttk.Combobox(
            unsplit_box,
            textvariable=self.unsplit_front_var,
            values=[str(n) for n in FRONT_UNSPLIT_CHOICES],
            width=4,
            state="readonly",
        )
        self.unsplit_combo.pack(side="left")
        ttk.Label(unsplit_box, text="장").pack(side="left", padx=(2, 0))

        ttk.Checkbutton(
            opt_frame,
            text="외곽 흰 여백 자동 트림",
            variable=self.trim_margins_var,
        ).grid(row=0, column=4, sticky="w", padx=10)

        fmt_box = ttk.Frame(opt_frame)
        fmt_box.grid(row=0, column=5, sticky="e", padx=6)
        ttk.Label(fmt_box, text="저장 포맷:").pack(side="left", padx=(0, 4))
        ttk.Combobox(
            fmt_box,
            textvariable=self.output_format_var,
            values=["PNG", "JPG"],
            width=6,
            state="readonly",
        ).pack(side="left")

        # 분할 위치 비율 (슬라이더 + 키보드 직접 입력)
        ttk.Label(opt_frame, text="분할 위치 비율(0.10~0.90):").grid(row=1, column=0, sticky="w", padx=6, pady=6)
        ratio_ctrl = ttk.Frame(opt_frame)
        ratio_ctrl.grid(row=1, column=1, columnspan=2, sticky="w", padx=4)
        ttk.Scale(
            ratio_ctrl,
            from_=0.10,
            to=0.90,
            variable=self.split_ratio_var,
            orient="horizontal",
            length=160,
        ).pack(side="left", padx=(0, 6))
        self.split_entry = ttk.Entry(ratio_ctrl, textvariable=self.split_entry_var, width=8)
        self.split_entry.pack(side="left")
        self.split_entry.bind("<Return>", lambda _e: self._apply_split_entry())
        self.split_entry.bind("<FocusOut>", lambda _e: self._apply_split_entry())
        self.split_ratio_var.trace_add("write", self._on_split_scale_change)

        # 2면 판별 비율 (슬라이더 + 키보드 직접 입력)
        ttk.Label(opt_frame, text="2면 판별 비율 W/H(0.50~3.00):").grid(row=2, column=0, sticky="w", padx=6, pady=6)
        aspect_ctrl = ttk.Frame(opt_frame)
        aspect_ctrl.grid(row=2, column=1, columnspan=2, sticky="w", padx=4)
        ttk.Scale(
            aspect_ctrl,
            from_=0.50,
            to=3.00,
            variable=self.aspect_threshold_var,
            orient="horizontal",
            length=160,
        ).pack(side="left", padx=(0, 6))
        self.aspect_entry = ttk.Entry(aspect_ctrl, textvariable=self.aspect_entry_var, width=8)
        self.aspect_entry.pack(side="left")
        self.aspect_entry.bind("<Return>", lambda _e: self._apply_aspect_entry())
        self.aspect_entry.bind("<FocusOut>", lambda _e: self._apply_aspect_entry())
        self.aspect_threshold_var.trace_add("write", self._on_aspect_scale_change)

        btn_box = ttk.Frame(opt_frame)
        btn_box.grid(row=1, column=3, rowspan=2, columnspan=3, sticky="e", padx=6)

        ttk.Button(btn_box, text="설정 저장", command=self._save_settings_now).pack(side="left", padx=4)
        self.preview_btn = ttk.Button(btn_box, text="앞쪽 5장 미리보기", command=self._start_preview)
        self.preview_btn.pack(side="left", padx=4)
        self.run_btn = ttk.Button(btn_box, text="시행 (전체 분할 및 ZIP 압축)", command=self._start_full_process)
        self.run_btn.pack(side="left", padx=4)

        # 3. 앞쪽 5장 미리보기
        preview_outer = ttk.LabelFrame(self, text="3. 앞쪽 5장 미리보기 (선택된 첫 번째 ZIP 기준)")
        preview_outer.pack(fill="both", expand=True, **pad)

        self.canvas = tk.Canvas(preview_outer, highlightthickness=0)
        scrollbar = ttk.Scrollbar(preview_outer, orient="vertical", command=self.canvas.yview)
        self.preview_inner = ttk.Frame(self.canvas)

        self.preview_inner.bind(
            "<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        )
        self.canvas.create_window((0, 0), window=self.preview_inner, anchor="nw")
        self.canvas.configure(yscrollcommand=scrollbar.set)
        self.canvas.bind_all("<MouseWheel>", self._on_mousewheel)

        self.canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        # 4. 진행상황
        prog_frame = ttk.LabelFrame(self, text="4. 진행상황")
        prog_frame.pack(fill="x", **pad)

        self.progress = ttk.Progressbar(prog_frame, mode="determinate", maximum=100)
        self.progress.pack(fill="x", padx=8, pady=(6, 2))

        ttk.Label(prog_frame, textvariable=self.status_var).pack(anchor="w", padx=8, pady=(0, 6))

    def _attach_auto_save_traces(self) -> None:
        for var in (
            self.output_dir_var,
            self.reading_order_var,
            self.aspect_threshold_var,
            self.split_ratio_var,
            self.unsplit_front_var,
            self.trim_margins_var,
            self.output_format_var,
        ):
            var.trace_add("write", lambda *_: self._save_settings_silently())

    def _collect_settings_dict(self) -> Dict[str, Any]:
        cfg = self._get_config()
        return {
            "zip_files": [str(p) for p in self.zip_files],
            "output_dir": self.output_dir_var.get().strip(),
            **asdict(cfg),
        }

    def _save_settings_silently(self) -> None:
        if self._syncing_controls:
            return
        try:
            self.settings_store.save(self._collect_settings_dict())
        except Exception:
            pass

    def _save_settings_now(self) -> None:
        self._apply_split_entry(show_warning=False)
        self._apply_aspect_entry(show_warning=False)
        try:
            self.settings_store.save(self._collect_settings_dict())
            self.status_var.set(f"설정을 저장했습니다 → {self.settings_store.settings_path}")
        except Exception as exc:
            messagebox.showerror("설정 저장 오류", str(exc))

    def _on_close(self) -> None:
        self._save_settings_silently()
        self.destroy()

    def _on_split_scale_change(self, *_: object) -> None:
        if self._syncing_controls:
            return
        self._syncing_controls = True
        try:
            val = round(float(self.split_ratio_var.get()), 3)
            self.split_entry_var.set(f"{val:.3f}")
        finally:
            self._syncing_controls = False

    def _on_aspect_scale_change(self, *_: object) -> None:
        if self._syncing_controls:
            return
        self._syncing_controls = True
        try:
            val = round(float(self.aspect_threshold_var.get()), 2)
            self.aspect_entry_var.set(f"{val:.2f}")
        finally:
            self._syncing_controls = False

    def _apply_split_entry(self, show_warning: bool = True) -> None:
        raw = self.split_entry_var.get().strip()
        try:
            parsed = float(raw)
        except ValueError:
            if show_warning:
                messagebox.showwarning("입력 형식 오류", "분할 위치 비율은 숫자(예: 0.50)로 입력해주세요.")
            self.split_entry_var.set(f"{self.split_ratio_var.get():.3f}")
            return

        clamped = max(0.10, min(0.90, parsed))
        self._syncing_controls = True
        try:
            self.split_ratio_var.set(clamped)
            self.split_entry_var.set(f"{clamped:.3f}")
        finally:
            self._syncing_controls = False
        self._save_settings_silently()

    def _apply_aspect_entry(self, show_warning: bool = True) -> None:
        raw = self.aspect_entry_var.get().strip()
        try:
            parsed = float(raw)
        except ValueError:
            if show_warning:
                messagebox.showwarning("입력 형식 오류", "2면 판별 비율은 숫자(예: 1.15)로 입력해주세요.")
            self.aspect_entry_var.set(f"{self.aspect_threshold_var.get():.2f}")
            return

        clamped = max(0.50, min(3.00, parsed))
        self._syncing_controls = True
        try:
            self.aspect_threshold_var.set(clamped)
            self.aspect_entry_var.set(f"{clamped:.2f}")
        finally:
            self._syncing_controls = False
        self._save_settings_silently()

    def _on_mousewheel(self, event: tk.Event) -> None:
        if self.canvas.winfo_exists():
            self.canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

    def _refresh_zip_listbox(self) -> None:
        self.zip_listbox.delete(0, tk.END)
        for idx, p in enumerate(self.zip_files, start=1):
            self.zip_listbox.insert(tk.END, f"{idx}. {p}")

    def _add_zip_files(self) -> None:
        paths = filedialog.askopenfilenames(
            title="만화 이미지 압축파일 선택 (여러 개 선택 가능)",
            filetypes=[("ZIP files", "*.zip"), ("All files", "*.*")],
        )
        if not paths:
            return

        existing = {str(p.resolve()) for p in self.zip_files if p.exists()} | {str(p) for p in self.zip_files}
        added = 0
        for raw in paths:
            p = Path(raw)
            key = str(p.resolve()) if p.exists() else str(p)
            if key not in existing:
                self.zip_files.append(p)
                existing.add(key)
                added += 1

        if added > 0:
            self._refresh_zip_listbox()
            self._save_settings_silently()
            self.status_var.set(f"ZIP 파일 {added}개 추가됨 (총 {len(self.zip_files)}개 대기 중)")

    def _remove_selected_zips(self) -> None:
        selected = list(self.zip_listbox.curselection())
        if not selected:
            return
        for idx in reversed(selected):
            if 0 <= idx < len(self.zip_files):
                del self.zip_files[idx]
        self._refresh_zip_listbox()
        self._save_settings_silently()

    def _clear_zip_list(self) -> None:
        self.zip_files.clear()
        self._refresh_zip_listbox()
        self._save_settings_silently()

    def _browse_output_dir(self) -> None:
        current = self.output_dir_var.get().strip()
        initial_dir = current if current and Path(current).is_dir() else ""
        selected = filedialog.askdirectory(title="분할 ZIP 저장 폴더 선택", initialdir=initial_dir)
        if selected:
            self.output_dir_var.set(selected)

    def _get_target_preview_zip(self) -> Optional[Path]:
        if not self.zip_files:
            return None
        sel = self.zip_listbox.curselection()
        if sel:
            return self.zip_files[sel[0]]
        return self.zip_files[0]

    def _resolve_output_zip(self, input_zip: Path) -> Path:
        out_dir_str = self.output_dir_var.get().strip()
        if out_dir_str:
            return Path(out_dir_str) / f"{input_zip.stem}_split.zip"
        return default_output_zip_for(input_zip)

    def _get_unsplit_front_count(self) -> int:
        try:
            val = int(self.unsplit_front_var.get().strip())
        except ValueError:
            val = 0
        return max(0, min(5, val))

    def _get_config(self) -> SplitConfig:
        return SplitConfig(
            reading_order_mode=self.reading_order_var.get(),
            spread_aspect_ratio_threshold=float(self.aspect_threshold_var.get()),
            split_ratio=float(self.split_ratio_var.get()),
            unsplit_front_pages=self._get_unsplit_front_count(),
            trim_outer_margins=bool(self.trim_margins_var.get()),
            output_format=self.output_format_var.get().upper(),
        ).validated()

    def _set_busy(self, busy: bool) -> None:
        self._is_busy = busy
        state = "disabled" if busy else "normal"
        self.preview_btn.config(state=state)
        self.run_btn.config(state=state)

    def _update_progress(self, value: float, message: str) -> None:
        self.after(0, lambda: (self.progress.config(value=value), self.status_var.set(message)))

    def _clear_preview(self) -> None:
        for child in self.preview_inner.winfo_children():
            child.destroy()
        self._preview_photo_refs.clear()

    def _render_preview_items(self, source_zip_name: str, items: List[PreviewItem]) -> None:
        self._clear_preview()
        if not items:
            ttk.Label(self.preview_inner, text="미리볼 이미지가 없습니다.").pack(pady=20)
            return

        ttk.Label(
            self.preview_inner,
            text=f"미리보기 대상 ZIP: {source_zip_name} (앞쪽 {len(items)}장)",
            font=("TkDefaultFont", 9, "bold"),
        ).pack(anchor="w", padx=8, pady=(6, 2))

        running_page_no = 1
        for idx, item in enumerate(items, start=1):
            badge = "단일면(표지/1면 유지)" if item.is_single_page else f"2면 분할 ({item.detected_order.upper()})"
            row = ttk.LabelFrame(self.preview_inner, text=f"[원본 {idx}번째] {item.source_name} — {badge}")
            row.pack(fill="x", padx=8, pady=6)

            for p_img in item.pages:
                thumb = self._make_thumbnail(p_img, max_w=240, max_h=320)
                tk_img = ImageTk.PhotoImage(thumb)
                self._preview_photo_refs.append(tk_img)

                box = ttk.Frame(row)
                box.pack(side="left", padx=10, pady=6)
                ttk.Label(box, text=f"출력 순서 #{running_page_no} ({p_img.width}x{p_img.height})").pack()
                ttk.Label(box, image=tk_img).pack(pady=2)
                running_page_no += 1

            info_lines = [
                f"원본 크기: {item.original_size[0]} x {item.original_size[1]}",
                f"생성 페이지 수: {len(item.pages)}장",
                f"판별 근거: {item.detection_reason}",
            ]
            ttk.Label(row, text="\n".join(info_lines), justify="left", wraplength=380).pack(
                side="left", padx=14, anchor="center"
            )

        for item in items:
            for p_img in item.pages:
                p_img.close()

    @staticmethod
    def _make_thumbnail(img: Image.Image, max_w: int, max_h: int) -> Image.Image:
        copy = img.copy()
        copy.thumbnail((max_w, max_h), Image.Resampling.LANCZOS)
        return copy

    def _start_preview(self) -> None:
        if self._is_busy:
            return
        self._apply_split_entry(show_warning=False)
        self._apply_aspect_entry(show_warning=False)

        target_zip = self._get_target_preview_zip()
        if target_zip is None:
            messagebox.showwarning("입력 누락", "ZIP 파일을 먼저 추가해주세요.")
            return

        self._set_busy(True)
        self.progress.config(value=0)
        threading.Thread(
            target=self._worker_preview,
            args=(target_zip, self._get_config()),
            daemon=True,
        ).start()

    def _worker_preview(self, zip_path: Path, config: SplitConfig) -> None:
        try:
            self._update_progress(10, f"'{zip_path.name}' 이미지 목록을 불러오는 중...")
            members = ZipArchiveRepository.list_image_members(zip_path)
            if not members:
                raise ValueError("ZIP 파일 내에 지원되는 이미지가 없습니다.")

            target_members = members[: self.PREVIEW_LIMIT]
            loaded = ZipArchiveRepository.load_images_from_zip(zip_path, target_members)
            processor = MangaPageProcessor(config)

            items: List[PreviewItem] = []
            total = len(loaded)
            for i, (name, img) in enumerate(loaded, start=1):
                self._update_progress(15 + (i / total) * 80, f"앞쪽 {total}장 미리보기 생성 중 ({i}/{total})...")
                force_single = i <= config.unsplit_front_pages
                items.append(processor.process_image(img, source_name=name, force_single_page=force_single))
                img.close()

            self.after(0, lambda: self._render_preview_items(zip_path.name, items))
            self._update_progress(100, f"'{zip_path.name}' 앞쪽 {len(items)}장 미리보기 완료. [시행]을 눌러주세요.")
        except Exception as exc:
            self._update_progress(0, f"미리보기 오류: {exc}")
            self.after(0, lambda err=str(exc): messagebox.showerror("오류", err))
        finally:
            self.after(0, lambda: self._set_busy(False))

    def _start_full_process(self) -> None:
        if self._is_busy:
            return
        self._apply_split_entry(show_warning=False)
        self._apply_aspect_entry(show_warning=False)
        self._save_settings_silently()

        if not self.zip_files:
            messagebox.showwarning("입력 누락", "처리할 ZIP 파일을 1개 이상 추가해주세요.")
            return

        files_snapshot = list(self.zip_files)
        self._set_busy(True)
        self.progress.config(value=0)
        threading.Thread(
            target=self._worker_full_process,
            args=(files_snapshot, self._get_config()),
            daemon=True,
        ).start()

    def _worker_full_process(self, zip_list: List[Path], config: SplitConfig) -> None:
        processor = MangaPageProcessor(config)
        ext = "jpg" if config.output_format == "JPG" else "png"
        pil_format = "JPEG" if config.output_format == "JPG" else "PNG"

        total_zips = len(zip_list)
        completed_zips: List[Tuple[Path, int, int]] = []

        try:
            for z_idx, zip_path in enumerate(zip_list, start=1):
                temp_dir = Path(tempfile.mkdtemp(prefix="manga_split_"))
                out_zip_path = self._resolve_output_zip(zip_path)
                try:
                    base_pct = ((z_idx - 1) / total_zips) * 100.0
                    span_pct = 100.0 / total_zips

                    self._update_progress(
                        base_pct + span_pct * 0.05,
                        f"[{z_idx}/{total_zips}] '{zip_path.name}' 목록 읽는 중...",
                    )
                    members = ZipArchiveRepository.list_image_members(zip_path)
                    if not members:
                        raise ValueError(f"'{zip_path.name}' 내에 지원되는 이미지가 없습니다.")

                    total_imgs = len(members)
                    pad_width = max(4, len(str(total_imgs * 2)) + 1)
                    page_counter = 1

                    for idx, member_name in enumerate(members, start=1):
                        inner_ratio = 0.05 + (idx / total_imgs) * 0.80
                        self._update_progress(
                            base_pct + span_pct * inner_ratio,
                            f"[{z_idx}/{total_zips}] {zip_path.name} — {idx}/{total_imgs}장 처리 중 (누적 {page_counter - 1}쪽)",
                        )
                        loaded = ZipArchiveRepository.load_images_from_zip(zip_path, [member_name])
                        if not loaded:
                            continue
                        _, raw_img = loaded[0]
                        try:
                            force_single = idx <= config.unsplit_front_pages
                            result = processor.process_image(
                                raw_img,
                                source_name=member_name,
                                force_single_page=force_single,
                            )
                            for page_img in result.pages:
                                out_name = f"{page_counter:0{pad_width}d}.{ext}"
                                save_path = temp_dir / out_name
                                if pil_format == "JPEG":
                                    page_img.save(save_path, format=pil_format, quality=config.jpeg_quality, optimize=True)
                                else:
                                    page_img.save(save_path, format=pil_format, optimize=True)
                                page_counter += 1
                                page_img.close()
                        finally:
                            raw_img.close()

                    self._update_progress(
                        base_pct + span_pct * 0.90,
                        f"[{z_idx}/{total_zips}] '{out_zip_path.name}' ZIP 압축 중...",
                    )
                    ZipArchiveRepository.build_zip_from_folder(temp_dir, out_zip_path)
                    completed_zips.append((out_zip_path, total_imgs, page_counter - 1))
                finally:
                    shutil.rmtree(temp_dir, ignore_errors=True)

            self._update_progress(100, f"전체 {len(completed_zips)}개 ZIP 파일 분할 및 압축 완료!")
            summary_lines = [f"총 {len(completed_zips)}개 압축파일 처리가 완료되었습니다.\n"]
            for out_p, src_cnt, out_cnt in completed_zips:
                summary_lines.append(f"• {out_p.name}: 원본 {src_cnt}장 → {out_cnt}쪽 ({out_p})")

            self.after(0, lambda msg="\n".join(summary_lines): messagebox.showinfo("완료", msg))
        except Exception as exc:
            self._update_progress(0, f"처리 중 오류 발생: {exc}")
            self.after(0, lambda err=str(exc): messagebox.showerror("오류", err))
        finally:
            self.after(0, lambda: self._set_busy(False))


if __name__ == "__main__":
    app = MangaSplitterApp()
    app.mainloop()