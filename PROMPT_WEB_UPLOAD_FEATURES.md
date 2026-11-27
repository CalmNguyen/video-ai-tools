# Prompt: nâng cấp tính năng đăng video YouTube / X trên web

> Dán toàn bộ file này cho AI đang code web. Nội dung dựa trên tool desktop VideoAI (Python), tool này đã chạy thật với YouTube Data API v3 và X API v2. Code tham khảo: `gemini_full_video_editor/youtube_upload.py`, `upload_dialog.py`, `youtube_schedule.py`, `thumbnail_gen.py`, `x_upload.py`, `BULK_METADATA_FORMAT.md`.

---

## Bối cảnh

Web hiện có form **"Đăng lên"** cho một video đã tạo. Form này quá đơn giản so với những gì YouTube API làm được:

- Chọn nền tảng bằng **radio** nên chỉ đăng được YouTube **hoặc** X, không đăng cả hai cùng lúc.
- Chỉ có: tiêu đề (mặc định là tên file `final-video-cb75...`), mô tả, thẻ, chế độ hiển thị, ảnh thumbnail (chọn file), playlist (**phải dán link hoặc ID bằng tay**).
- Không chọn được ngôn ngữ, danh mục, lịch đăng, nội dung cho trẻ em, khai báo nội dung AI.
- Không xem và không sửa được video **đã có** trên kênh: không đổi title, description, thumbnail, playlist sau khi đăng.
- Giới hạn "2/3 lượt đăng YouTube" mỗi ngày (giữ nguyên).

Nhiệm vụ: đọc code web hiện tại, liệt kê cái đã có, cái thiếu, cái làm sai so với tài liệu này, rồi làm theo **thứ tự ưu tiên ở cuối file**. Giữ nguyên style và stack đang dùng.

---

## 0. Nền tảng kỹ thuật (làm trước)

### Quyền OAuth
- Hiện web có thể chỉ xin `youtube.upload`, scope này **không đủ** để đọc playlist, liệt kê video hay sửa video. Cần thêm scope:
  - `https://www.googleapis.com/auth/youtube.upload`
  - `https://www.googleapis.com/auth/youtube` (playlist, sửa video, thumbnail, đọc video của kênh)
- Xin `access_type=offline` và `prompt=consent` để có refresh token. Lưu refresh token ở server, mã hóa.
- Kênh đã kết nối nhưng thiếu scope: kiểm tra danh sách scope đã cấp (trả về khi đổi token, hoặc gọi tokeninfo). Thiếu thì hiện nút **"Kết nối lại để cấp thêm quyền"**, đừng để API báo 403 rồi mới biết.
- Refresh token bị thu hồi hoặc hết hạn (`invalid_grant`): đánh dấu kênh "Cần kết nối lại" và hiện rõ trong danh sách kênh.

### Quota YouTube (quan trọng với web nhiều người dùng)
- Quota **10.000 unit/ngày tính cho cả Google Cloud project**, nghĩa là **mọi người dùng của web dùng chung**. Giới hạn "lượt" của từng user phải tính sao cho cả project không vượt quota.
- Chi phí tham khảo:
  - `*.list`: 1 unit mỗi lần gọi.
  - `videos.update`, `thumbnails.set`, `playlistItems.insert`, `playlists.insert`, `videos.delete`: 50 unit.
  - `search.list`: 100 unit.
  - `videos.insert`: **kiểm tra bảng quota mới nhất** (https://developers.google.com/youtube/v3/determine_quota_cost) vì Google đã đổi giá trước đây.
- Cache danh sách playlist và danh sách video, có nút "Tải lại" để làm mới chủ động. Tránh `search.list` khi không cần.
- Đếm riêng **lượt đăng** (insert) và **lượt sửa** (update/thumbnail). Sửa video không trừ vào lượt đăng nhưng có giới hạn riêng hợp lý.
- Lỗi `quotaExceeded`: báo "YouTube đã hết quota hôm nay, thử lại sau 15:00 giờ Việt Nam (14:00 vào mùa hè)". Quota reset lúc 0:00 giờ Thái Bình Dương; tính giờ bằng múi `America/Los_Angeles`, đừng ghi cứng. Không báo lỗi chung chung.

### Job nền
- Upload và đặt thumbnail chạy bằng **job nền** (queue + worker), không chạy trong request HTTP. Trình duyệt chỉ theo dõi tiến độ (polling hoặc SSE). Đóng tab không làm dừng job.
- Video lấy từ storage (R2/S3), upload **resumable** theo chunk (8 MB), không đọc cả file vào RAM.
- Lỗi 500/502/503/504 hoặc lỗi mạng: thử lại tối đa 6 lần, chờ tăng dần giữa các lần.

---

## 1. Form "Đăng lên" (nâng cấp form hiện tại)

### Nền tảng
- Đổi **radio → checkbox**: tick được YouTube, X, hoặc cả hai. Dưới mỗi nền tảng là danh sách tài khoản đã kết nối để chọn (dropdown), ví dụ `TTS For Free. AI Voice action · @ttsforfree`.
- Giữ nút **+ Kết nối YouTube**, **+ Kết nối X**, **Tải lại**.
- Mỗi nền tảng đã tick có khung trường riêng (bên dưới). Nền tảng không tick thì ẩn khung đó.

### Trường YouTube
| Trường | Cách làm |
|---|---|
| **Tiêu đề** | Bộ đếm `x/100`. Mặc định **không dùng tên file kiểu `final-video-<hash>`**: nếu video có script hoặc SRT thì gợi ý tiêu đề từ nội dung (có nút "Tạo bằng AI" nếu web có AI), không có thì để trống và bắt nhập. |
| **Mô tả** | Textarea lớn. Bộ đếm **byte** `x/5000`: YouTube tính theo byte UTF-8, tiếng Việt có dấu tốn 2–3 byte mỗi ký tự. |
| **Thẻ** | Nhập dạng chip/tag. Bộ đếm tổng `x/500`: mỗi tag tính độ dài, +2 nếu tag có dấu cách, +1 dấu phẩy giữa các tag. Bỏ trùng, bỏ `#` ở đầu. |
| **Chế độ hiển thị** | Công khai / Không công khai / Riêng tư. |
| **Lên lịch** | Checkbox "Lên lịch đăng" + chọn ngày giờ + **múi giờ** (mặc định UTC+7). Bật thì gửi `privacyStatus: "private"` và `status.publishAt` (RFC 3339 có offset), và khóa ô chế độ hiển thị kèm ghi chú "Video để Riêng tư, tự công khai đúng giờ". Giờ phải cách hiện tại ít nhất 15 phút. |
| **Ngôn ngữ video** | Dropdown có tìm kiếm. Đặt cả `snippet.defaultLanguage` và `snippet.defaultAudioLanguage`. Danh sách lấy từ `i18nLanguages.list?hl=vi` (cache lâu) hoặc danh sách cố định: vi, en, es, es-419, pt, pt-BR, fr, de, it, ru, id, ms, fil, th, ja, ko, zh-CN, zh-TW, hi, ar, tr. Hiển thị tên bản địa: "Tiếng Việt", "English", "Español". Tự đoán theo ngôn ngữ giọng TTS của video và nhớ lựa chọn lần trước. |
| **Danh mục** | Dropdown từ `videoCategories.list?regionCode=VN&hl=vi`, chỉ hiện mục `assignable=true`. Mặc định 28 (Khoa học & Công nghệ) hoặc lựa chọn lần trước. |
| **Playlist** | **Dropdown playlist của kênh** từ `playlists.list?mine=true&part=snippet,contentDetails` (phân trang 50/lần). Hiện tên playlist + số video, cho chọn **nhiều playlist**. Có mục **"+ Tạo playlist mới"** (gọi `playlists.insert` với tên + chế độ hiển thị). Vẫn cho dán link hoặc ID: tách `list=` từ URL. |
| **Thumbnail** | Chọn file + **ảnh xem trước** + ghi chú tỉ lệ: 16:9 (1280×720 trở lên) cho video ngang, 9:16 cho Shorts. Server tự nén JPEG nếu ảnh vượt giới hạn (kiểm tra giới hạn hiện tại của `thumbnails.set` trong docs). Ghi chú: kênh phải **xác minh số điện thoại** mới đặt được thumbnail riêng. |
| **Dành cho trẻ em** | Có / Không (bắt buộc theo luật COPPA) → `status.selfDeclaredMadeForKids`. |
| **Nội dung do AI tạo** | Checkbox "Có giọng nói / hình ảnh do AI tạo trông như thật" → `status.containsSyntheticMedia`. Mặc định bật vì video dùng giọng AI. |
| **Báo cho người đăng ký** | Checkbox → tham số `notifySubscribers` của `videos.insert`. |

Thứ tự sau khi upload xong:
1. `videos.insert` (`part=snippet,status`).
2. Có thumbnail: **chờ `processingDetails.processingStatus == "succeeded"`** (poll 10 giây/lần, tối đa 15 phút) rồi mới `thumbnails.set`. Shorts đặt thumbnail sớm sẽ không ăn.
3. `playlistItems.insert` cho từng playlist đã chọn.
4. Thumbnail hoặc playlist lỗi thì chỉ là **cảnh báo** ("Đã đăng, nhưng chưa đặt được thumbnail: ..."), video vẫn tính là thành công. Có nút thử lại riêng phần bị lỗi.

### Trường X
- Ô nội dung bài + bộ đếm **theo cách X đếm**:
  - chuẩn hóa NFC;
  - mã ký tự 0–4351, 8192–8205, 8208–8223, 8242–8247 = 1, còn lại = 2 ("ệ", "ố" = 2; "à", "đ" = 1; emoji = 2);
  - mỗi link = 23.
- Giới hạn 280, hoặc 25.000 nếu tài khoản bật "X Premium".
- Mặc định nội dung = tiêu đề + tối đa 5 hashtag lấy từ mô tả. Người dùng chưa sửa bài X thì bài **tự cập nhật theo tiêu đề**.
- X **không hẹn giờ được**: ghi chú "Bài X đăng ngay khi bấm Đăng".

### Nút Đăng
- Ghi rõ đăng gì: "Đăng lên YouTube + X", hoặc "Lên lịch YouTube 21:00 13/11 + đăng X ngay".
- Kiểm tra trước khi gửi: thiếu tiêu đề, vượt giới hạn ký tự, chưa chọn tài khoản, kênh thiếu quyền. Báo lỗi ngay **cạnh trường bị sai**.
- Mỗi nền tảng chạy độc lập: YouTube lỗi thì X vẫn đăng, và ngược lại. Hiện kết quả riêng từng nền tảng kèm link (Studio: `https://studio.youtube.com/video/<id>/edit`, bài X: `https://x.com/i/status/<id>`).

---

## 2. Trang mới: "Video trên kênh" (quản lý video đã có)

Tab hoặc trang riêng cho mỗi kênh YouTube đã kết nối.

### Liệt kê video
1. `channels.list?mine=true&part=contentDetails` để lấy playlist `uploads`.
2. `playlistItems.list` lấy video ID theo trang (50/lần).
3. `videos.list?part=snippet,status,contentDetails,statistics,processingDetails,fileDetails&id=...` theo lô 50.
   - `fileDetails` chỉ chủ kênh đọc được; dùng để biết video dọc hay ngang.
   - Video **riêng tư hoặc đã lên lịch** có thể thiếu trong playlist uploads. Có nút "Quét thêm video riêng tư/lên lịch" dùng `search.list?forMine=true&type=video` (100 unit/trang, nên không chạy tự động).
4. Bảng hiển thị:
   - ảnh thumbnail nhỏ, tiêu đề, trạng thái (Công khai / Không công khai / Riêng tư / **Đã lên lịch dd/mm hh:mm**);
   - ngày đăng, thời lượng (`contentDetails.duration`), **Shorts/ngang**, lượt xem;
   - ngôn ngữ, đã có thumbnail riêng hay chưa (`contentDetails.hasCustomThumbnail`).
5. Lọc theo trạng thái, playlist, ngôn ngữ, Shorts/ngang. Tìm theo tiêu đề. Phân trang.
6. Video đã đăng từ web nhưng không còn trên kênh: đánh dấu "Đã xoá trên YouTube" (web hiện đã có chữ "đã xoá hoặc..."). Cho phép **đăng lại**, kèm hộp xác nhận.

### Sửa một video (modal giống form đăng)
- Sửa được: tiêu đề, mô tả, thẻ, ngôn ngữ, danh mục, chế độ hiển thị, lịch đăng, trẻ em, nội dung AI, playlist, thumbnail.
- **`videos.update` ghi đè toàn bộ phần được gửi**: gửi `snippet` thiếu `description` hoặc `tags` thì YouTube **xóa** các trường đó. Làm đúng như sau:
  1. Đọc lại video ngay trước khi lưu (`videos.list part=snippet,status`).
  2. Gộp thay đổi của người dùng vào dữ liệu vừa đọc.
  3. Gửi **đầy đủ** `snippet` (bắt buộc có `title` và `categoryId`), và `status` nếu có đổi.
- `publishAt` chỉ đặt được khi video đang **Riêng tư và chưa từng công khai**. Video đã công khai thì ẩn ô lịch.
- Thumbnail mới: `thumbnails.set`, xong thì làm mới ảnh trong bảng (thêm `?v=<timestamp>` vì ảnh bị cache).
- Playlist:
  - so playlist hiện tại của video với lựa chọn mới;
  - thêm bằng `playlistItems.insert`;
  - bỏ bằng `playlistItems.delete` theo ID của mục trong playlist;
  - tìm ID mục bằng `playlistItems.list?playlistId=...&videoId=...`.
- Nút **"Mở trong YouTube Studio"**.

### Sửa hàng loạt (chọn nhiều video bằng checkbox)
- Đặt ngôn ngữ, thêm vào playlist, đổi chế độ hiển thị, đổi danh mục.
- **Lên lịch hàng loạt** cho các video Riêng tư: chọn ngày bắt đầu, các thứ trong tuần (gõ nhanh `2 4 6 7 CN`), một hoặc nhiều giờ, múi giờ. Xếp slot theo thứ tự đang chọn:
  - duyệt từng ngày từ ngày bắt đầu, bỏ ngày không thuộc thứ đã chọn;
  - duyệt giờ tăng dần, slot phải ≥ hiện tại + 15 phút;
  - có tùy chọn "tiếp nối sau video đã lên lịch muộn nhất của kênh".
- Thêm hoặc thay đoạn chữ trong mô tả: ví dụ chèn link kênh hoặc hashtag vào cuối mô tả của mọi video đã chọn. Có **xem trước trước/sau** khi lưu.
- **Nhập nhanh title/description** cho nhiều video, theo đúng `BULK_METADATA_FORMAT.md` (JSON hoặc text khối `=== VIDEO n ===`). Ghép theo tên file, rồi theo thứ tự. Có bảng xem trước video ↔ tiêu đề mới. Có **Xuất JSON/text** theo cùng định dạng.
- Mỗi thay đổi tốn 50 unit/video: hiện **ước tính quota** trước khi chạy ("Sửa 12 video ≈ 600 unit"). Chạy bằng job nền, báo kết quả từng video.

---

## 3. Tùy chọn nâng cao (làm sau)

- **Tiêu đề và mô tả nhiều ngôn ngữ**: `part=localizations` trong `videos.update`. Ví dụ video tiếng Việt có thêm tiêu đề/mô tả tiếng Anh và tiếng Tây Ban Nha; người xem thấy theo ngôn ngữ của họ. Có nút dịch bằng AI.
- **Thumbnail tạo bằng AI** cho video mới hoặc video đã có:
  - Gemini image: `gemini-3-pro-image`, `gemini-3.1-flash-image`, `gemini-3.1-flash-lite-image`. Gọi `generate_content` với `response_modalities=["IMAGE"]`, `image_config.aspect_ratio` = `9:16`/`16:9`.
  - fal.ai FLUX: `POST https://fal.run/fal-ai/flux-pro/kontext/text-to-image`.
  - Cắt giữa về 1920×1080 hoặc 1080×1920, chạy song song tối đa 4 ảnh.
  - Với SDK `google-genai` phải **giữ biến client** trong suốt lệnh gọi. Gọi kiểu `genai.Client(...).models.generate_content(...)` trên một dòng sẽ bị lỗi "client has been closed" lúc được lúc không.
- **Xoá video** (`videos.delete`), có hộp xác nhận nhập lại tên video.
- **Phụ đề**: tải file SRT của video lên YouTube bằng `captions.insert` với ngôn ngữ tương ứng (web đã có SRT từ TTS).

---

## 4. Lưu ý hiển thị cho người dùng

- Shorts: API đặt thumbnail vẫn thành công (`hasCustomThumbnail = true`), nhưng **feed Shorts không hiện thumbnail**. Thumbnail chỉ thấy ở trang kênh, tìm kiếm, gợi ý. Video riêng tư/lên lịch và cache cũng làm chưa thấy ngay. Ghi một dòng giải thích cạnh ô thumbnail khi video là Shorts.
- App OAuth đang ở chế độ **Testing**: chỉ Gmail có trong Test users đăng nhập được, và refresh token hết hạn sau 7 ngày. Muốn dùng thật thì đưa app lên Production.
- Thông báo lỗi bằng tiếng Việt dễ hiểu:
  - `quotaExceeded`: hết quota hôm nay.
  - `uploadLimitExceeded`: kênh chạm giới hạn đăng trong ngày.
  - `forbidden`: thiếu quyền hoặc kênh chưa xác minh.
  - `invalidTitle` / `invalidDescription` / `invalidTags`: chỉ ra trường bị sai.
  - Lỗi thumbnail riêng: kênh chưa xác minh số điện thoại.
- Mọi nút bấm phải có phản hồi (đang chạy, xong, lỗi). Không để người dùng bấm mà không thấy gì.

---

## Thứ tự ưu tiên

1. Scope OAuth đủ quyền, nút "Kết nối lại", đếm quota ở mức project.
2. Form đăng: checkbox nhiều nền tảng, **dropdown playlist** (+ tạo mới), **ngôn ngữ**, danh mục, lên lịch, trẻ em, nội dung AI, xem trước thumbnail, bộ đếm ký tự đúng.
3. Đặt thumbnail sau khi xử lý xong, cảnh báo riêng cho thumbnail/playlist lỗi.
4. Trang **Video trên kênh**: liệt kê, lọc, **sửa tiêu đề/mô tả/thẻ/ngôn ngữ/playlist/thumbnail** (gộp dữ liệu trước khi `videos.update`).
5. Sửa hàng loạt + lên lịch hàng loạt + nhập/xuất title/description.
6. Phần nâng cao: nhiều ngôn ngữ, thumbnail AI, phụ đề, xoá video.

## Kiểm thử tối thiểu
- Sửa chỉ tiêu đề của video có mô tả và tags: sau khi lưu, **mô tả và tags vẫn còn nguyên**.
- Chọn 2 playlist khi đăng: video có trong cả 2. Bỏ 1 playlist khi sửa: video chỉ còn trong playlist còn lại.
- Lên lịch: video ở chế độ Riêng tư với `publishAt` đúng múi giờ. Đặt giờ trong quá khứ thì báo lỗi ngay ở form.
- Lên lịch hàng loạt "2 4 6 7 CN", 21:00, UTC+7 cho 5 video: ra 5 slot đúng thứ, đúng giờ.
- Bộ đếm X: "Xin chào" = 8, "Việt" = 5, một link dài = 23.
- Mô tả tiếng Việt dài: cắt đúng 5000 byte, không vỡ ký tự.
- Kênh kết nối chỉ với scope `youtube.upload`: hiện nút "Kết nối lại để cấp thêm quyền" thay vì lỗi 403.
- Tick cả YouTube và X, YouTube trả `quotaExceeded`: bài X vẫn đăng được, và mỗi nền tảng hiện kết quả riêng.
