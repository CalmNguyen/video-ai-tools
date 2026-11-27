"""
Video library: pick a folder, see every video (by folder or as one list) with its
language, long/short, shorts already made, language versions (VI/EN/ES...), SRT/title
and YouTube state; filter what still needs work.

Needs ffprobe (ffmpeg) on PATH.
"""

from gemini_full_video_editor.video_library_app import main


if __name__ == "__main__":
    main()
