"""
Many short videos + their SRTs -> Gemini writes one long-form script -> TTS For Free
voice -> clips cut and joined into one long video, leftover pauses removed.

Install:
    pip install -U google-genai requests cryptography
    (FFmpeg and ffprobe must be in PATH)
"""

from gemini_full_video_editor.long_video_app import main


if __name__ == "__main__":
    main()
