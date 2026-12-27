"""Local Marker/Surya OCR adapter for the Windows desktop application."""

import ctypes
import json
import os
import re
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from ctypes import wintypes
from difflib import SequenceMatcher
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Sequence

import numpy as np
from bs4 import BeautifulSoup
from PIL import Image

from core import ChapterCandidate, OcrResult, ROOT

if TYPE_CHECKING:
    from marker.renderers.json import JSONBlockOutput, JSONOutput
    from surya.inference.schema import BatchOutputItem


def validate_responses(results: Sequence["BatchOutputItem"], expected: int) -> None:
    if len(results) != expected or any(result.error for result in results):
        raise RuntimeError("Surya returned an incomplete or failed inference response.")
    if any(result.finish_reason == "length" for result in results):
        raise RuntimeError("Surya reached the output token limit; the page may be truncated.")


def furniture_ranges(full: str, clean: str) -> tuple[tuple[int, int], ...]:
    removals = []
    for operation, start, end, _, _ in SequenceMatcher(None, full, clean, autojunk=False).get_opcodes():
        if operation == "delete":
            removals.append((start, end))
        elif operation != "equal":
            raise ValueError("Could not safely align cleaned OCR with the original page.")
    return tuple(removals)


def first_line_indent(image: Image.Image, layout: dict) -> dict | None:
    """Detect a clear first-line inset relative to repeated body-text margins."""
    pages = layout.get("children") or []
    if len(pages) != 1:
        return None
    page = pages[0]
    page_bbox = page.get("bbox")
    if (not isinstance(page_bbox, list) or len(page_bbox) != 4
            or not all(isinstance(value, (int, float)) and np.isfinite(value) for value in page_bbox)):
        return None
    px0, py0, px1, py1 = page_bbox
    if px1 <= px0 or py1 <= py0:
        return None
    blocks = [block for block in (page.get("children") or [])
              if block.get("block_type") not in {"PageHeader", "PageFooter"}]
    if not blocks or blocks[0].get("block_type") != "Text" or not blocks[0].get("id"):
        return None
    text_blocks = []
    for block in blocks:
        if block.get("block_type") != "Text":
            break
        bbox = block.get("bbox")
        if (not isinstance(bbox, list) or len(bbox) != 4
                or not all(isinstance(value, (int, float)) and np.isfinite(value) for value in bbox)
                or bbox[0] < px0 or bbox[1] < py0 or bbox[2] > px1 or bbox[3] > py1
                or bbox[0] >= bbox[2] or bbox[1] >= bbox[3]):
            return None
        text_blocks.append(bbox)
        if len(text_blocks) == 4:
            break
    first = text_blocks[0]
    if first[2] - first[0] < 0.55 * (px1 - px0):
        return None
    if image.width > 1600:
        image = image.resize((1600, max(1, round(image.height * 1600 / image.width))),
                             Image.Resampling.LANCZOS)
    scale_x = image.width / (px1 - px0)
    scale_y = image.height / (py1 - py0)
    boxes = [
        (max(0, int((x0 - px0) * scale_x)), max(0, int((y0 - py0) * scale_y)),
         min(image.width, int(np.ceil((x1 - px0) * scale_x))),
         min(image.height, int(np.ceil((y1 - py0) * scale_y))))
        for x0, y0, x1, y1 in text_blocks
    ]
    x0 = max(0, min(box[0] for box in boxes) - 2)
    x1 = min(image.width, max(box[2] for box in boxes) + 2)
    y0 = boxes[0][1]
    y1 = min(max(box[3] for box in boxes), y0 + int(image.height * 0.4), y0 + image.width)
    if x1 <= x0 or y1 <= y0:
        return None
    gray = np.asarray(image.crop((x0, y0, x1, y1)).convert("L"))
    if np.percentile(gray, 90) < 190:
        return None
    ink = gray < 160
    mask = np.zeros(ink.shape, dtype=bool)
    for bx0, by0, bx1, by1 in boxes:
        mask[max(0, by0 - y0):min(y1, by1) - y0,
             max(0, bx0 - x0):min(x1, bx1) - x0] = True
    ink &= mask
    active = np.count_nonzero(ink, axis=1) >= max(8, int(image.width * 0.015))
    edges = np.diff(np.concatenate(([False], active, [False])).astype(np.int8))
    bands = []
    for start, end in zip(np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)):
        if end - start < max(3, image.width // 300):
            continue
        columns = np.flatnonzero(np.count_nonzero(ink[start:end], axis=0) >= 2)
        if columns.size and columns[-1] - columns[0] >= image.width * 0.3:
            bands.append((int(start), int(end), int(columns[0] + x0), int(columns[-1] + x0)))
    if len(bands) < 4:
        return None
    first_line = bands[0]
    heights = [end - start for start, end, _, _ in bands[:10]]
    height = float(np.median(heights))
    if (first_line[0] > height or first_line[0] + y0 >= boxes[0][3]
            or first_line[3] - first_line[2] < image.width * 0.55):
        return None
    tolerance = max(3, height * 0.3)
    starts = [line[2] for line in bands[1:12]]
    margins = [position for position in starts
               if sum(abs(other - position) <= tolerance for other in starts) >= 3]
    if not margins:
        return None
    margin = min(margins)
    if first_line[2] - margin < max(height * 0.9, image.width * 0.02):
        return None
    return {"block_id": blocks[0]["id"]}


def layout_chapters(layout: "JSONOutput", full: str,
                    convert_html: Callable[[str], str]) -> tuple[ChapterCandidate, ...]:
    from marker.renderers.markdown import cleanup_text

    headings: list[tuple[str, str, str]] = []

    def visit(block: "JSONBlockOutput") -> None:
        if block.block_type == "SectionHeader":
            title = BeautifulSoup(block.html, "html.parser").get_text(" ", strip=True)
            if title:
                headings.append((block.id, title, cleanup_text(convert_html(block.html))))
        for child in block.children or []:
            visit(child)

    for page in layout.children:
        visit(page)
    offsets: dict[str, list[int]] = {}
    for _, _, fragment in headings:
        if fragment and fragment not in offsets:
            offsets[fragment] = [
                match.start() for match in re.finditer(
                    r"(?m)^" + re.escape(fragment) + r"(?=\n|$)", full
                )
            ]
    counts = {fragment: sum(item[2] == fragment for item in headings) for _, _, fragment in headings}
    result = []
    for block_id, title, fragment in headings:
        matches = offsets.get(fragment, [])
        offset = matches.pop(0) if len(matches) == counts[fragment] else None
        if offset is not None:
            counts[fragment] -= 1
        strong = bool(re.fullmatch(r"\d+", title) or re.match(
            r"(?i)^chapter\s+(?:\d+|[ivxlcdm]+|one|two|three|four|five|six|seven|eight|nine|ten)\b",
            title,
        ))
        result.append(ChapterCandidate(title, offset, block_id, strong and offset is not None))
    return tuple(result)


@contextmanager
def server_job(process: subprocess.Popen):
    """Ensure Windows terminates the owned server if the worker is killed."""
    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class IoCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_ulonglong) for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicLimits),
            ("IoInfo", IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.SetInformationJobObject.restype = wintypes.BOOL
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        limits = ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = 0x2000
        if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())
        handle = kernel.OpenProcess(0x100 | 0x1, False, process.pid)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not kernel.AssignProcessToJobObject(job, handle):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel.CloseHandle(handle)
        yield
    finally:
        kernel.CloseHandle(job)


@contextmanager
def marker_backend():
    if os.name != "nt":
        raise RuntimeError("The Marker backend is currently configured for Windows only.")
    model_dir = ROOT / "models" / "surya-2.5"
    server_exe = ROOT / "tools" / "llama" / "llama-server.exe"
    model = model_dir / "surya-2.5.gguf"
    mmproj = model_dir / "surya-2.5-mmproj.gguf"
    for path in (server_exe, model, mmproj):
        if not path.is_file():
            raise RuntimeError(f"Marker prerequisite missing: {path}. See README for setup.")

    cache = ROOT / "models" / "marker-cache"
    temp = cache / "temp"
    temp.mkdir(parents=True, exist_ok=True)
    os.environ.update({
        "USERPROFILE": str(cache), "HOME": str(cache),
        "APPDATA": str(cache), "LOCALAPPDATA": str(cache),
        "HF_HOME": str(cache / "huggingface"), "XDG_CACHE_HOME": str(cache),
        "HF_HUB_OFFLINE": "1", "SURYA_INFERENCE_BACKEND": "llamacpp",
        "SURYA_INFERENCE_KEEP_ALIVE": "false", "SURYA_INFERENCE_PARALLEL": "1",
        "TORCH_DEVICE": "cpu", "NO_PROXY": "127.0.0.1,localhost",
        "TEMP": str(temp), "TMP": str(temp),
    })
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    process = subprocess.Popen([
        str(server_exe), "-m", str(model), "--mmproj", str(mmproj),
        "-ngl", "0", "--host", "127.0.0.1", "--port", str(port),
        "--parallel", "1", "--ctx-size", "16384", "--alias",
        "datalab-to/surya-ocr-2.5", "--jinja", "--special", "--log-disable",
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
       creationflags=subprocess.CREATE_NO_WINDOW | subprocess.IDLE_PRIORITY_CLASS)
    try:
        with server_job(process):
            deadline = time.monotonic() + 180
            while True:
                if process.poll() is not None:
                    raise RuntimeError(f"Local OCR server exited with code {process.returncode}.")
                try:
                    with urllib.request.urlopen(f"{url}/health", timeout=2) as response:
                        if response.status == 200:
                            break
                except (urllib.error.URLError, TimeoutError):
                    pass
                if time.monotonic() >= deadline:
                    raise TimeoutError("Local OCR server did not start within 180 seconds.")
                time.sleep(0.5)
            os.environ["SURYA_INFERENCE_URL"] = f"{url}/v1"
            from marker.converters.pdf import PdfConverter
            from marker.models import create_model_dict, shutdown_models
            from marker.output import text_from_rendered
            from marker.renderers.json import JSONRenderer
            from surya.inference import SuryaInferenceManager

            class RecordingManager(SuryaInferenceManager):
                def __init__(self):
                    super().__init__(method="llamacpp")
                    self.responses = []

                def generate(self, batch):
                    results = super().generate(batch)
                    for result in results:
                        self.responses.append({
                            "raw": result.raw, "token_count": result.token_count,
                            "error": result.error, "finish_reason": result.finish_reason,
                        })
                    validate_responses(results, len(batch))
                    return results

            manager = RecordingManager()
            models = create_model_dict(inference_manager=manager, load_indra=False)
            converter = PdfConverter(artifact_dict=models, config={
                "mode": "vllm", "force_ocr": True, "use_llm": False,
                "extract_images": False, "disable_tqdm": True,
            })
            full_renderer = converter.renderer(config={
                **converter.config,
                "keep_pageheader_in_output": True, "keep_pagefooter_in_output": True,
            })
            clean_renderer = converter.resolve_dependencies(converter.renderer)
            layout_renderer = JSONRenderer(config={
                **converter.config,
                "keep_pageheader_in_output": True, "keep_pagefooter_in_output": True,
            })

            class Backend:
                def recognize(self, image: Image.Image, project: Path) -> OcrResult:
                    manager.responses.clear()
                    with tempfile.NamedTemporaryFile(dir=project, suffix=".png", delete=False) as temporary:
                        path = Path(temporary.name)
                    try:
                        image.save(path, format="PNG")
                        document = converter.build_document(str(path))
                        clean, _, _ = text_from_rendered(clean_renderer(document))
                        full, _, _ = text_from_rendered(full_renderer(document))
                        layout = layout_renderer(document)
                        if not manager.responses:
                            raise RuntimeError("Surya returned no inference response for the page.")
                        layout_data = layout.model_dump(mode="json")
                        indent = first_line_indent(image, layout_data)
                        if indent is not None:
                            layout_data["scanconverter_first_line_indent"] = indent
                        return OcrResult(
                            full, json.dumps(manager.responses, ensure_ascii=False),
                            furniture_ranges(full, clean),
                            json.dumps(layout_data, ensure_ascii=False),
                            layout_chapters(layout, full, full_renderer.md_cls.convert),
                        )
                    finally:
                        path.unlink(missing_ok=True)

            try:
                yield Backend()
            finally:
                shutdown_models(models)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
