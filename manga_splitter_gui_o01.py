from __future__ import annotations

import re
import shutil
import tempfile
import threading
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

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


def natural_sort_key(path_str: str) -> List[object]:
    """파일명 내 숫자를 자연스러운 순서(1, 2, 10)로 정렬하기 위한 키를 생성합니다."""
    parts = re.split(r"(\d+)", path_str.lower())
    return [int(part) if part.isdigit() else part for part in parts]


@dataclass(frozen=True)
class SplitConfig:
    """만화 2면 분할 및 자동 판별 설정."""

    reading_order_mode: str = "auto"  # "auto", "rtl", "ltr"
    default_order_on_auto_fallback: str = "rtl"  # 자동 판별 불확실 시 기본 순서
    spread_aspect_ratio_threshold: float = 1.15  # w/h가 이 값 이상이면 2면 스프레드로 판별
    split_ratio: float = 0.50  # 2면 분할 기준 비율 (0.50 = 정중앙)
    trim_outer_margins: bool = True  # 외곽 불필요한 단색 여백 자동 트림 여부
    margin_threshold: int = 245  # 여백 판별 밝기 임계값 (0~255)
    output_format: str = "PNG"  # "PNG" 또는 "JPG"
    jpeg_quality: int = 95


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
        # 좌/우 하단 페이지 번호가 위치하는 영역 크롭
        corner_w = max(40, int(w * 0.14))
        corner_h = max(35, int(h * 0.09))
        left_bottom = content_img.crop((0, max(0, h - corner_h), min(w, corner_w), h))
        right_bottom = content_img.crop((max(0, w - corner_w), max(0, h - corner_h), w, h))

        # 1) Tesseract OCR이 가능하면 페이지 번호 숫자 비교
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

        # 2) OCR 미사용 또는 숫자 미인식 시 하단 코너 잉크 밀도 휴리스틱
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
            # 작은 숫자를 키우면 인식률이 개선됨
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
        self.config = config
        self.cropper = MarginCropper(margin_threshold=config.margin_threshold)
        self.detector = SpreadDetector(config)

    def process_image(self, img: Image.Image, source_name: str = "") -> PreviewItem:
        rgb = img.convert("RGB")
        orig_size = rgb.size

        if self.config.trim_outer_margins:
            left, top, right, bottom = self.cropper.find_content_bbox(rgb)
        else:
            left, top, right, bottom = 0, 0, rgb.width, rgb.height

        content_img = rgb.crop((left, top, right, bottom))
        content_w, content_h = content_img.size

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
    """입력, 앞쪽 5장 미리보기, 실행 및 진행상황 확인을 제공하는 GUI."""

    PREVIEW_LIMIT = 5

    def __init__(self) -> None:
        super().__init__()
        self.title("만화 페이지 분할 & ZIP 압축기 (표지·순서 자동판별)")
        self.geometry("1160x820")
        self.minsize(980, 700)

        self.zip_path_var = tk.StringVar()
        self.output_zip_var = tk.StringVar()
        self.reading_order_var = tk.StringVar(value="auto")
        self.aspect_threshold_var = tk.DoubleVar(value=1.15)
        self.trim_margins_var = tk.BooleanVar(value=True)
        self.split_ratio_var = tk.DoubleVar(value=0.50)
        self.output_format_var = tk.StringVar(value="PNG")

        ocr_note = "OCR 활성화됨" if HAS_TESSERACT else "OCR 미설치(시각특징/기본값 폴백)"
        self.status_var = tk.StringVar(
            value=f"ZIP 파일을 선택하고 [앞쪽 5장 미리보기]를 눌러주세요. ({ocr_note})"
        )

        self._preview_photo_refs: List[ImageTk.PhotoImage] = []
        self._is_busy = False

        self._build_ui()

    def _build_ui(self) -> None:
        pad = {"padx": 10, "pady": 6}

        # 1. 파일 경로 선택
        io_frame = ttk.LabelFrame(self, text="1. 입/출력 ZIP 파일 설정")
        io_frame.pack(fill="x", **pad)

        ttk.Label(io_frame, text="원본 ZIP:").grid(row=0, column=0, sticky="w", padx=6, pady=6)
        ttk.Entry(io_frame, textvariable=self.zip_path_var).grid(row=0, column=1, sticky="ew", padx=6, pady=6)
        ttk.Button(io_frame, text="찾아보기", command=self._browse_input_zip).grid(row=0, column=2, padx=6, pady=6)

        ttk.Label(io_frame, text="저장 ZIP:").grid(row=1, column=0, sticky="w", padx=6, pady=6)
        ttk.Entry(io_frame, textvariable=self.output_zip_var).grid(row=1, column=1, sticky="ew", padx=6, pady=6)
        ttk.Button(io_frame, text="저장 위치", command=self._browse_output_zip).grid(row=1, column=2, padx=6, pady=6)

        io_frame.columnconfigure(1, weight=1)

        # 2. 자동 판별 및 분할 옵션
        opt_frame = ttk.LabelFrame(self, text="2. 자동 판별·분할 옵션 및 작업 실행")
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

        ttk.Checkbutton(opt_frame, text="외곽 흰 여백 자동 트림", variable=self.trim_margins_var).grid(
            row=0, column=3, sticky="w", padx=10
        )

        ttk.Label(opt_frame, text="저장 포맷:").grid(row=0, column=4, sticky="e", padx=4)
        ttk.Combobox(
            opt_frame,
            textvariable=self.output_format_var,
            values=["PNG", "JPG"],
            width=6,
            state="readonly",
        ).grid(row=0, column=5, sticky="w", padx=4)

        ttk.Label(opt_frame, text="분할 위치 비율:").grid(row=1, column=0, sticky="w", padx=6, pady=6)
        ttk.Scale(
            opt_frame,
            from_=0.40,
            to=0.60,
            variable=self.split_ratio_var,
            orient="horizontal",
            length=150,
        ).grid(row=1, column=1, sticky="w", padx=4)
        self.ratio_label = ttk.Label(opt_frame, text="50.0%")
        self.ratio_label.grid(row=1, column=2, sticky="w")
        self.split_ratio_var.trace_add("write", self._on_ratio_change)

        ttk.Label(opt_frame, text="2면 판별 비율(W/H):").grid(row=2, column=0, sticky="w", padx=6, pady=6)
        ttk.Scale(
            opt_frame,
            from_=1.00,
            to=1.50,
            variable=self.aspect_threshold_var,
            orient="horizontal",
            length=150,
        ).grid(row=2, column=1, sticky="w", padx=4)
        self.aspect_label = ttk.Label(opt_frame, text="1.15")
        self.aspect_label.grid(row=2, column=2, sticky="w")
        self.aspect_threshold_var.trace_add("write", self._on_aspect_change)

        btn_box = ttk.Frame(opt_frame)
        btn_box.grid(row=1, column=3, rowspan=2, columnspan=3, sticky="e", padx=6)

        self.preview_btn = ttk.Button(btn_box, text="앞쪽 5장 미리보기", command=self._start_preview)
        self.preview_btn.pack(side="left", padx=4)

        self.run_btn = ttk.Button(btn_box, text="시행 (전체 분할 및 ZIP 압축)", command=self._start_full_process)
        self.run_btn.pack(side="left", padx=4)

        # 3. 앞쪽 5장 미리보기
        preview_outer = ttk.LabelFrame(self, text="3. 앞쪽 5장 미리보기 (표지/단일면 유지 및 2면 분할 결과)")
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

    def _on_ratio_change(self, *_: object) -> None:
        self.ratio_label.config(text=f"{self.split_ratio_var.get() * 100:.1f}%")

    def _on_aspect_change(self, *_: object) -> None:
        self.aspect_label.config(text=f"{self.aspect_threshold_var.get():.2f}")

    def _on_mousewheel(self, event: tk.Event) -> None:
        if self.canvas.winfo_exists():
            self.canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

    def _browse_input_zip(self) -> None:
        path = filedialog.askopenfilename(
            title="만화 이미지 압축파일 선택",
            filetypes=[("ZIP files", "*.zip"), ("All files", "*.*")],
        )
        if not path:
            return
        self.zip_path_var.set(path)
        src = Path(path)
        self.output_zip_var.set(str(src.with_name(f"{src.stem}_split.zip")))

    def _browse_output_zip(self) -> None:
        current = self.output_zip_var.get().strip()
        initial_dir = str(Path(current).parent) if current else ""
        initial_file = Path(current).name if current else "split_manga.zip"
        path = filedialog.asksaveasfilename(
            title="분할 결과 ZIP 저장 위치",
            initialdir=initial_dir,
            initialfile=initial_file,
            defaultextension=".zip",
            filetypes=[("ZIP files", "*.zip")],
        )
        if path:
            self.output_zip_var.set(path)

    def _get_config(self) -> SplitConfig:
        return SplitConfig(
            reading_order_mode=self.reading_order_var.get(),
            spread_aspect_ratio_threshold=float(self.aspect_threshold_var.get()),
            split_ratio=float(self.split_ratio_var.get()),
            trim_outer_margins=bool(self.trim_margins_var.get()),
            output_format=self.output_format_var.get().upper(),
        )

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

    def _render_preview_items(self, items: List[PreviewItem]) -> None:
        self._clear_preview()
        if not items:
            ttk.Label(self.preview_inner, text="미리볼 이미지가 없습니다.").pack(pady=20)
            return

        running_page_no = 1
        for idx, item in enumerate(items, start=1):
            badge = "단일면(표지/1면 유지)" if item.is_single_page else f"2면 분할 ({item.detected_order.upper()})"
            row = ttk.LabelFrame(self.preview_inner, text=f"[{idx}/{len(items)}] {item.source_name} — {badge}")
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
        zip_str = self.zip_path_var.get().strip()
        if not zip_str:
            messagebox.showwarning("입력 누락", "원본 ZIP 파일을 먼저 선택해주세요.")
            return

        self._set_busy(True)
        self.progress.config(value=0)
        threading.Thread(
            target=self._worker_preview,
            args=(Path(zip_str), self._get_config()),
            daemon=True,
        ).start()

    def _worker_preview(self, zip_path: Path, config: SplitConfig) -> None:
        try:
            self._update_progress(10, "압축파일 이미지 목록을 불러오는 중...")
            members = ZipArchiveRepository.list_image_members(zip_path)
            if not members:
                raise ValueError("ZIP 파일 내에 지원되는 이미지가 없습니다.")

            target_members = members[: self.PREVIEW_LIMIT]
            loaded = ZipArchiveRepository.load_images_from_zip(zip_path, target_members)
            processor = MangaPageProcessor(config)

            items: List[PreviewItem] = []
            total = len(loaded)
            for i, (name, img) in enumerate(loaded, start=1):
                self._update_progress(15 + (i / total) * 80, f"앞쪽 {total}장 자동 판별 및 미리보기 생성 중 ({i}/{total})...")
                items.append(processor.process_image(img, source_name=name))
                img.close()

            self.after(0, lambda: self._render_preview_items(items))
            self._update_progress(100, f"앞쪽 {len(items)}장 미리보기 완료. 결과가 맞으면 [시행]을 눌러주세요.")
        except Exception as exc:
            self._update_progress(0, f"미리보기 오류: {exc}")
            self.after(0, lambda err=str(exc): messagebox.showerror("오류", err))
        finally:
            self.after(0, lambda: self._set_busy(False))

    def _start_full_process(self) -> None:
        if self._is_busy:
            return
        zip_str = self.zip_path_var.get().strip()
        out_str = self.output_zip_var.get().strip()
        if not zip_str:
            messagebox.showwarning("입력 누락", "원본 ZIP 파일을 선택해주세요.")
            return
        if not out_str:
            messagebox.showwarning("입력 누락", "저장할 ZIP 파일 경로를 지정해주세요.")
            return

        self._set_busy(True)
        self.progress.config(value=0)
        threading.Thread(
            target=self._worker_full_process,
            args=(Path(zip_str), Path(out_str), self._get_config()),
            daemon=True,
        ).start()

    def _worker_full_process(self, zip_path: Path, out_zip_path: Path, config: SplitConfig) -> None:
        temp_dir = Path(tempfile.mkdtemp(prefix="manga_split_"))
        try:
            self._update_progress(5, "압축파일에서 이미지 목록을 읽는 중...")
            members = ZipArchiveRepository.list_image_members(zip_path)
            if not members:
                raise ValueError("ZIP 파일 내에 지원되는 이미지가 없습니다.")

            processor = MangaPageProcessor(config)
            total = len(members)
            ext = "jpg" if config.output_format == "JPG" else "png"
            pil_format = "JPEG" if config.output_format == "JPG" else "PNG"
            pad_width = max(4, len(str(total * 2)) + 1)

            page_counter = 1
            single_count = 0
            spread_count = 0

            for idx, member_name in enumerate(members, start=1):
                self._update_progress(
                    5 + (idx / total) * 80,
                    f"처리 중 {idx}/{total} ({Path(member_name).name}) — 현재 {page_counter - 1}페이지 누적",
                )
                loaded = ZipArchiveRepository.load_images_from_zip(zip_path, [member_name])
                if not loaded:
                    continue
                _, raw_img = loaded[0]
                try:
                    result = processor.process_image(raw_img, source_name=member_name)
                    if result.is_single_page:
                        single_count += 1
                    else:
                        spread_count += 1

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

            self._update_progress(90, f"총 {page_counter - 1}개 페이지를 순서대로 배치하여 ZIP 압축 중...")
            ZipArchiveRepository.build_zip_from_folder(temp_dir, out_zip_path)

            summary = (
                f"분할 및 압축이 완료되었습니다.\n\n"
                f"원본 처리: {total}장 (단일면 {single_count}장 / 2면 분할 {spread_count}장)\n"
                f"최종 페이지: {page_counter - 1}장\n"
                f"저장 위치: {out_zip_path}"
            )
            self._update_progress(100, f"완료! 총 {page_counter - 1}페이지 저장됨 → {out_zip_path}")
            self.after(0, lambda msg=summary: messagebox.showinfo("완료", msg))
        except Exception as exc:
            self._update_progress(0, f"처리 중 오류 발생: {exc}")
            self.after(0, lambda err=str(exc): messagebox.showerror("오류", err))
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)
            self.after(0, lambda: self._set_busy(False))


if __name__ == "__main__":
    app = MangaSplitterApp()
    app.mainloop()