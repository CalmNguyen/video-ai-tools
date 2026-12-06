"""
Quick render: cover burned-in text (blur / pixelate / black), burn a new subtitle where you drag it,
add a logo and replace the audio — for many videos with one shared layout.

Install:
    FFmpeg and ffprobe must be in PATH (no API key needed).
"""

from gemini_full_video_editor.quick_render_app import main


if __name__ == "__main__":
    main()
