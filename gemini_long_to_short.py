"""
Long video -> Gemini picks short ideas -> rewrites one script per short -> TTS For Free
voice -> 9:16 shorts with the leftover pauses cut out.

Install:
    pip install -U google-genai requests cryptography
    (FFmpeg and ffprobe must be in PATH)
"""

from gemini_full_video_editor.short_video_app import main


if __name__ == "__main__":
    main()
