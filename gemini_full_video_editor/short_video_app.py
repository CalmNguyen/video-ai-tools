from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import tkinter as tk

from .gemini_client import GeminiJsonClient
from .long_video import FRAME_PORTRAIT, LongScript, SourceVideo, parse_seconds
from .long_video_app import PACKAGE_ROOT, Job, LongVideoWindow, Project, VideoItem, clock, safe_name
from .short_video import find_short_ideas, generate_short_script


_DETAIL_ITEM = re.compile(r"^\s*(V\d+)(?:\s+([\d:.,]+)\s*-\s*([\d:.,]+))?\s*$", re.IGNORECASE)


class ShortVideoWindow(LongVideoWindow):
    """Long video(s) -> Gemini picks short ideas -> one rewritten script per short -> TTS -> 9:16 shorts."""

    SETTINGS_FILE = PACKAGE_ROOT / "gemini_long_to_short.settings.json"
    TITLE = "Video dài → nhiều Short (Gemini viết lại kịch bản → TTS → cắt khoảng lặng)"
    DEFAULT_NAME = "short"
    DEFAULT_FRAME = FRAME_PORTRAIT
    LENGTH_TO_MINUTES = 1 / 60
    LENGTH_SPIN = {"from_": 15, "to": 180, "increment": 5}
    DEFAULT_LENGTH = "45"
    SHOW_ORDER = False
    T = {
        "item": "short",
        "step1": "1. Gemini tìm ý tưởng short",
        "length": "Mỗi short (giây)",
        "count": "Số short (0 = Gemini tự quyết)",
        "step1_prompt": "Prompt tìm ý tưởng (kiểu short muốn có: mẹo, lỗi sai, so sánh, kết quả...)",
        "script_prompt": "Prompt viết kịch bản short (giọng văn, kiểu hook, CTA... dùng cho mọi short)",
        "projects": "Short → mỗi dòng 1 short dọc",
        "project_col": "Short",
        "videos_label": "Đoạn nguồn (V1 120-185; V1 300-320)",
        "new_project": "Short mới từ video đang chọn",
        "hint": "Thêm video dài → 1. Tìm ý tưởng short → xem/sửa → 2. Viết kịch bản → 3. Tạo giọng + dựng short.",
        "step1_done": "Đã có {count} ý tưởng short. Xem/sửa rồi bấm 2. Viết kịch bản.",
    }

    # ---------- source ranges in the detail field ----------
    def _detail_text(self, project: Project, keys: dict[Path, str]) -> str:
        if not project.focus:
            return "; ".join(keys.get(path, "?") for path in project.videos)
        return "; ".join(f"{keys.get(path, '?')} {start:g}-{end:g}" for path, start, end in project.focus)

    def _parse_detail(self, text: str) -> tuple[list[Path], list[tuple[Path, float, float]]]:
        """'V1 120-185; V2' -> videos + ranges ('V2' alone = the whole video)."""
        by_key = {key.upper(): path for path, key in self._keys().items()}
        durations = {self.items[iid].path: self.items[iid].duration for iid in self.tree.get_children()}
        videos: list[Path] = []
        focus: list[tuple[Path, float, float]] = []
        for part in re.split(r"[;\n]", text):
            if not part.strip():
                continue
            match = _DETAIL_ITEM.match(part)
            if not match:
                raise ValueError(f"Không hiểu '{part.strip()}'. Ví dụ đúng: V1 120-185; V1 2:00-2:30")
            path = by_key.get(match.group(1).upper())
            if path is None:
                raise ValueError(f"Không có video {match.group(1).upper()} trong danh sách bên trái.")
            if match.group(2):
                start, end = parse_seconds(match.group(2)), parse_seconds(match.group(3))
                if start is None or end is None or end <= start:
                    raise ValueError(f"Đoạn '{part.strip()}' không hợp lệ.")
            else:
                start, end = 0.0, durations[path]
            focus.append((path, start, min(end, durations[path])))
            if path not in videos:
                videos.append(path)
        if not focus:
            raise ValueError("Nhập ít nhất một đoạn, ví dụ: V1 120-185")
        return videos, focus

    def _default_project(self) -> Project:
        raise ValueError(
            "Chưa có short nào. Bấm 1. Gemini tìm ý tưởng short, "
            "hoặc chọn video rồi bấm 'Short mới từ video đang chọn'."
        )

    # ---------- step 1: ideas ----------
    def _group(
        self, items: dict[str, VideoItem], all_sources: list[SourceVideo], config: dict[str, Any]
    ) -> list[Job]:
        self._ensure_srts([source.path for source in all_sources], items, config)
        sources = [source for source in self._with_cues(all_sources, items) if source.cues]
        if not sources:
            raise RuntimeError("Tất cả SRT đều rỗng.")
        self._log(f"Gemini đang tìm ý tưởng short trong {len(sources)} video...")
        client = GeminiJsonClient(config["gemini_key"], config["script_model"], self._log, self.cancel_event)
        ideas = find_short_ideas(
            client, sources, config["group_count"], config["minutes"] * 60, config["language"], config["group_prompt"]
        )
        by_key = {source.key: source for source in sources}
        created: list[tuple[str, Project]] = []
        jobs: list[Job] = []
        for number, idea in enumerate(ideas, start=1):
            focus = [(by_key[key].path, start, end) for key, start, end in idea.focus]
            videos = list(dict.fromkeys(path for path, _, _ in focus))
            footage = sum(end - start for _, start, end in focus)
            project = Project(
                idea.name,
                idea.topic,
                videos,
                f"{config['base_name']}_{number:02d}_{safe_name(idea.name, 40)}",
                status=f"Chưa có kịch bản ({clock(footage)} nguồn)",
                focus=focus,
            )
            pid = self._new_pid()
            created.append((pid, project))
            job_sources = [source for source in all_sources if source.path in videos]
            jobs.append(Job(pid, idea.name, idea.topic, videos, project.file_name, "", job_sources, list(focus)))
        self.events.put(("projects", created))
        return jobs

    # ---------- step 2: one short script ----------
    def _generate_script(
        self, client: GeminiJsonClient, job: Job, sources: list[SourceVideo], config: dict[str, Any]
    ) -> LongScript:
        keys = {source.path: source.key for source in sources}
        focus = [(keys[path], start, end) for path, start, end in job.focus if path in keys]
        if not focus:
            # No ranges given: the whole video(s) of this short.
            focus = [(source.key, 0.0, source.duration) for source in sources]
        return generate_short_script(
            client, sources, focus, job.name, job.topic, config["language"], config["minutes"] * 60, config["extra"]
        )


def main() -> None:
    root = tk.Tk()
    ShortVideoWindow(root)
    root.mainloop()
