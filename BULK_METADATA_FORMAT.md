# Định dạng nhập hàng loạt title / description

Tool VideoAI (cửa sổ **Upload YouTube / X**, các nút **Copy JSON**, **Copy text**, **Lưu file...**) xuất title, description, tags và nội dung bài X cho nhiều video cùng lúc.

Trang admin lên lịch cần có ô **"Nhập nhanh title/description"**: người dùng dán JSON hoặc text vào (hoặc chọn file `.json`/`.txt`), trang admin tự điền thông tin cho các video vừa upload.

Hai định dạng dưới đây chứa cùng một dữ liệu. Importer nên nhận cả hai: nội dung bắt đầu bằng `{` hoặc `[` thì là JSON, còn lại là text.

## Các trường

| Trường | Bắt buộc | Ý nghĩa |
|---|---|---|
| `file` | có | Tên file video, gồm cả đuôi (vd `final-video-2072ce84.mp4`). Dùng để ghép với video đã upload. |
| `title` | có | Title YouTube (tối đa 100 ký tự). |
| `description` | có | Description YouTube, nhiều dòng, có hashtag ở cuối. |
| `tags` | không | Danh sách từ khóa. |
| `x_text` | không | Nội dung bài X; tool đã cắt sẵn theo giới hạn ký tự của X. Trống thì admin tự tạo bằng title + hashtag. |
| `language` | không | Mã ngôn ngữ video: `vi`, `en`, `es`, `es-419`, `pt-BR`… Trống = không đặt. |
| `thumbnail` | không | Tên file ảnh thumbnail, nằm cùng thư mục với video (vd `final-video-2072ce84_thumbnail.jpg`). |

## Ghép dữ liệu với video

1. Ghép theo `file`: so tên file, **không phân biệt hoa thường**, bỏ phần đường dẫn.
2. Bản ghi không khớp file nào: ghép lần lượt theo thứ tự với các video còn trống.
3. Thứ tự trong danh sách là thứ tự đăng. Lên lịch hàng loạt thì xếp slot theo thứ tự này.
4. Trước khi lưu, hiện bảng xem trước (video ↔ title) để người dùng kiểm tra lại.

## JSON

```json
{
  "version": 1,
  "videos": [
    {
      "file": "final-video-2072ce84.mp4",
      "title": "Crea tu Voz de IA Solo Describiéndola (Sin Grabar)",
      "description": "¿Quieres una voz única sin grabar nada?\n\nEn este video...\n\n#IA #VozIA #TTS",
      "tags": ["voz ia", "text to speech", "claude"],
      "x_text": "Crea tu Voz de IA Solo Describiéndola (Sin Grabar)\n\n#IA #VozIA #TTS",
      "language": "es",
      "thumbnail": "final-video-2072ce84_thumbnail.jpg"
    }
  ]
}
```

Importer cũng nên nhận một mảng trơn `[ {...}, {...} ]`, không có lớp `version`/`videos`.

## Text

```text
=== VIDEO 1 ===
File: final-video-2072ce84.mp4
Title: Crea tu Voz de IA Solo Describiéndola (Sin Grabar)
Tags: voz ia, text to speech, claude
Language: es
Thumbnail: final-video-2072ce84_thumbnail.jpg
X:
Crea tu Voz de IA Solo Describiéndola (Sin Grabar)

#IA #VozIA #TTS
Description:
¿Quieres una voz única sin grabar nada?

En este video...

#IA #VozIA #TTS

=== VIDEO 2 ===
File: final-video-5e556c2d.mp4
Title: Crear Vídeos con Claude y Voz IA Sin Sincronizar
Description:
...
```

Quy tắc đọc:
- Mỗi video bắt đầu bằng một dòng đúng dạng `=== VIDEO n ===`.
- Các trường một dòng `File:`, `Title:`, `Tags:` (cách nhau bằng dấu phẩy), `Language:`, `Thumbnail:` có thể bỏ qua nếu trống.
- `X:` và `Description:` là trường nhiều dòng: nội dung bắt đầu từ dòng ngay sau, giữ nguyên dòng trống bên trong.
  - `X:` kéo dài tới dòng `Description:`.
  - **`Description:` luôn là trường cuối của mỗi video** và kéo dài tới dòng `=== VIDEO` tiếp theo hoặc hết văn bản. Vì vậy trong description có dòng bắt đầu bằng `Title:` cũng không sao.
- Bỏ khoảng trắng và dòng trống ở đầu/cuối mỗi trường nhiều dòng.
- Chấp nhận cả xuống dòng kiểu `\r\n` lẫn `\n`; mã hóa UTF-8.

Code tham khảo (Python, có cả hàm đọc ngược `parse` / `parse_text`): [gemini_full_video_editor/metadata_export.py](gemini_full_video_editor/metadata_export.py).
