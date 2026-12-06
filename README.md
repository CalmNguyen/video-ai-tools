# VideoAI

Bộ tool desktop dùng Gemini để cắt Short, dựng video, làm phụ đề, lồng tiếng, dịch SRT và upload
hàng loạt lên YouTube / X / TikTok. Miễn phí, mã nguồn mở.

## Ủng hộ dự án

Nếu repo này giúp được bạn, cách ủng hộ tốt nhất là dùng **[TTS For Free](https://ttsforfree.com)**,
dịch vụ giọng đọc AI mà các tool lồng tiếng trong repo đang dùng (Thêm giọng từ SRT, Ghép video
dài, Video dài → Short, Localize hàng loạt). Có giọng miễn phí và API cho lập trình viên; mỗi
lượt bạn dùng là thêm thời gian để mình tiếp tục làm và cập nhật bộ tool này. Cảm ơn bạn!

**Dùng TTS For Free ngay trong Claude (MCP):** thêm custom connector với URL
`https://api.ttsforfree.com/mcp` là Claude tạo giọng đọc, lồng tiếng theo SRT, dịch và lồng tiếng
video, đăng lên YouTube / X chỉ bằng cách nhắn yêu cầu, không cần code.
Hướng dẫn: [ttsforfree.com/vi/claude-tts-connector](https://ttsforfree.com/vi/claude-tts-connector/)

> **Support this project:** if VideoAI is useful to you, the best way to support it is to use
> **[TTS For Free](https://ttsforfree.com)**, the AI voice service behind the voice-over tools in
> this repo. It has free voices and a developer API, and your usage keeps this project going.
>
> **Use it inside Claude (MCP):** add a custom connector with the URL `https://api.ttsforfree.com/mcp`
> and Claude can create voice-overs, dub from SRT, localize videos and publish to YouTube / X from
> a plain chat message, no code needed.
> Setup guide: [ttsforfree.com/en/claude-tts-connector](https://ttsforfree.com/en/claude-tts-connector/)

## Tải bản .exe (Windows, không cần cài Python)

1. Vào [Releases](https://github.com/CalmNguyen/video-ai-tools/releases/latest), tải `VideoAI-win64.zip`.
2. Giải nén, mở `VideoAI.exe`. Windows có thể báo "Windows protected your PC" vì exe chưa ký số:
   bấm **More info → Run anyway**.
3. Cài FFmpeg (một lần): mở PowerShell, chạy `winget install Gyan.FFmpeg`, rồi mở lại VideoAI.

Settings, API key, token YouTube được lưu cạnh `VideoAI.exe`; bản mới thì giải nén đè lên thư mục
cũ là giữ nguyên dữ liệu. Bản .exe có mọi tool trừ "Tải video" (cần chạy từ mã nguồn).

Tự build: `python build_exe.py` (tự tạo venv sạch trong `build/`, kết quả ở `dist/`).

## Mở tool

Chạy từ mã nguồn: `pip install -r requirements.txt` (cần cả FFmpeg trong PATH), rồi chạy một
file duy nhất và chọn tool trong cửa sổ launcher:

```powershell
python main.py
```

Góc phải launcher có ô `Ngôn ngữ / Language`: chọn **English** để toàn bộ giao diện các tool
(nút, nhãn, thông báo, trạng thái) chuyển sang tiếng Anh, chọn lại **Tiếng Việt** để về như cũ.
Lựa chọn được lưu trong `videoai_ui.settings.json` và áp dụng cho tool mở sau đó (tool đang mở
giữ ngôn ngữ cũ tới khi mở lại). Có thể ép ngôn ngữ bằng biến môi trường `VIDEOAI_LANG=en` / `vi`.
Bản dịch nằm trong `gemini_full_video_editor/i18n_en.py`; thêm câu mới thì thêm một dòng vào đó.

Màn hình nhỏ (laptop, Windows scale 125-150%): cửa sổ tool tự co cho vừa màn hình (to hơn màn
hình thì tự mở phóng to). Nếu nội dung vẫn không đủ chỗ, các ô chữ/bảng co lại trước, sau đó
cửa sổ hiện thanh cuộn (lăn chuột để cuộn, Shift + lăn để cuộn ngang) nên không nút nào bị che.
Màn hình lớn thì giao diện y như cũ.

Launcher có: Cắt Short từ video dài, Full Video Editor, Tự lên kịch bản + TTS +
dựng video, Sửa SRT bằng Gemini, Dịch nhiều file SRT, Video → SRT + Title/Desc (+ nhạc nền hàng loạt), Ghép nhiều
video thành video dài, Video dài → Short viết lại kịch bản, Thêm giọng từ SRT vào video, Cắt khoảng lặng MP3 + MP4, và Tải video.
Mỗi tool mở trong một cửa sổ riêng.

## Đăng Facebook Fanpage (Reel, video, ảnh, bài viết) qua Zernio

Dùng chung Zernio API key với TikTok, không cần tạo app Facebook:

**Trong cửa sổ Upload YouTube / X / TikTok** (Video → SRT + Title/Desc, Ghép video dài...): tick
`Đăng Facebook Fanpage (qua Zernio)`, bấm `Tải fanpage`, chọn trang và kiểu đăng (tự động Reel cho
video dọc 3–90 giây). Facebook dùng chung `Lên lịch đăng hàng loạt` với YouTube / TikTok, caption
= title + description; cột `Facebook` trong danh sách hiện trạng thái từng video.

Tool riêng `Đăng Facebook Fanpage` (launcher) dùng khi cần đăng ảnh, bài chữ, Story hoặc sửa caption từng bài:

1. Trên [zernio.com](https://zernio.com/dashboard): Connect account → Facebook, đăng nhập, chọn
   fanpage (bạn phải là Admin/Editor của trang).
2. Mở tool `Đăng Facebook Fanpage`, bấm `Zernio key + tải fanpage...` → `Kết nối + tải fanpage`.
3. `Thêm video...` (video dọc 3–90 giây tự thành **Reel**, còn lại là video thường), `Thêm ảnh`
   (tối đa 20 ảnh một bài) hoặc `Bài chữ`. Caption tự lấy title + description có sẵn cạnh video
   (file `_meta.json`, CSV, TXT như tool Upload YouTube); sửa caption, tiêu đề Reel, bình luận đầu
   (ví dụ link web) ở khung bên phải. Đổi được loại bài: Reel / Video thường / Ảnh / Bài chữ / Story.
4. `Đăng ngay tất cả`, hoặc `Lên lịch`: nhập giờ bắt đầu + số phút cách nhau → `Chia giờ...`
   (sửa giờ từng bài được). Zernio giữ bài và tự đăng đúng giờ, tắt máy cũng được.
5. `Cập nhật trạng thái` để xem bài đã lên chưa; nhấp đúp một dòng để mở bài trên Facebook.

Giới hạn của Facebook: Reel 3–90 giây, tối đa 30 Reel / 24 giờ mỗi trang; Story video ≤ 60 giây.
Bài đã gửi được ghi vào `facebook_post.history.json`; tool cảnh báo nếu một file đã từng đăng lên trang đó.

## Render nhanh: che chữ, phụ đề, logo, thay âm thanh

Dành cho video tải về (ví dụ phim Bilibili có phụ đề Trung in cứng) cần thay tiếng + phụ đề:

1. `Thêm file...`: chọn một lúc nhiều video + audio mới (MP3) + SRT; file tự ghép theo tên
   (`tap01.mp4` ↔ `tap01.mp3` / `tap01.vi.srt`). Không khớp tên thì chọn dòng, bấm `Gán audio` / `Gán SRT`.
2. Trên khung hình: kéo chỗ trống để vẽ vùng che chữ Trung / watermark (vẽ bao nhiêu vùng cũng
   được), kéo để di chuyển, kéo góc phải-dưới để đổi cỡ, chuột phải để xoá. Kiểu che: làm mờ,
   khảm pixel hoặc màu đen.
3. Kéo nhãn xanh `⇕ kéo phụ đề` để đặt phụ đề đúng chỗ; chỉnh font, cỡ, viền, nền hộp tối bên phải.
4. `Chọn ảnh...` ở mục Logo rồi kéo logo trên khung hình (góc phải-dưới để đổi cỡ).
5. Âm thanh: tick `Tắt âm thanh video gốc` để chỉ còn audio mới (bỏ tick để trộn với tiếng gốc).
6. `Xem trước thật` render đúng 1 khung hình để kiểm tra, rồi `Render tất cả`.

Bố cục lưu theo tỉ lệ khung hình nên dùng chung cho cả bộ phim (mọi tập, kể cả khác độ phân
giải) và được nhớ cho lần mở sau. Render bằng GPU nếu máy có (NVIDIA / Intel / AMD), không có
thì dùng CPU. Video ra nằm trong thư mục `rendered` cạnh video gốc (`<tên>_render.mp4`).

## Nhiều Gemini API key (Free / Paid) + tự chuyển khi hết quota

Ô Gemini API key ở mọi tool (Video → SRT, Ghép video dài, Video dài → Short, Sửa SRT, Dịch SRT,
Phân tích YouTube, Full Video Editor, Cắt Short, Tự lên kịch bản + TTS) là danh sách chọn dùng chung. Bấm
`Quản lý key...` để thêm key + ghi chú (ví dụ `Free`, `Paid`), sửa, xóa, đổi thứ tự. Key đã
nhập ở các tool trước đây được tự đưa vào danh sách với ghi chú `Key đã nhập trước đây` (đổi
ghi chú cho dễ nhận). Key lưu trong `api_keys.json` (đã gitignore).

Tự chuyển key: khi key đang dùng báo hết quota / quá giới hạn (lỗi 429, RESOURCE_EXHAUSTED),
tool tự chuyển sang key kế tiếp có tick `Tự chuyển sang key này khi key đang dùng hết quota`,
theo thứ tự trong danh sách, rồi chạy tiếp; trạng thái ghi rõ `Key Free (…1111) hết quota →
chuyển sang key Paid (…2222)`. Nên để key Free lên trên, Paid xuống dưới. Bỏ tick ở key nào
không muốn bị dùng tự động (ví dụ key paid chỉ muốn dùng khi tự chọn).

## Upload YouTube hàng loạt (YouTube Data API v3)

Có nút `Upload YouTube...` trong: Video → SRT + Title/Desc, Ghép nhiều video thành video dài,
Video dài → Short viết lại kịch bản, và Cắt Short từ video dài. Bấm nút sẽ mở cửa sổ duyệt
trước khi up: danh sách video (title/description/tags lấy sẵn từ kết quả Gemini), tick chọn,
sửa từng video, rồi xác nhận lần cuối mới upload.

Cài một lần:

```powershell
python -m pip install -U google-api-python-client google-auth-oauthlib google-auth-httplib2
```

Tạo OAuth client (miễn phí, làm một lần):

1. Vào https://console.cloud.google.com → tạo project → `APIs & Services` → `Library` → bật
   **YouTube Data API v3**.
2. `OAuth consent screen`: chọn External, điền tên app + email, thêm Gmail của kênh vào
   **Test users**.
3. `Credentials` → `Create credentials` → `OAuth client ID` → loại **Desktop app** → tải JSON.
4. Trong cửa sổ upload: `Chọn...` file JSON đó → `Thêm tài khoản...` → trình duyệt mở ra,
   chọn đúng kênh và cho phép → nhập ghi chú (ví dụ `Kênh 1 - hướng dẫn TTS`).

Nhiều kênh: bấm `Thêm tài khoản...` cho từng kênh (mỗi kênh đăng nhập một lần). Sau đó chỉ cần
chọn kênh trong ô `Tài khoản` (hiện `Tên kênh — ghi chú`), không phải đăng nhập lại; tool nhớ
kênh dùng lần trước. `Ghi chú...` để sửa ghi chú, `Xóa` để bỏ kênh. Token mỗi kênh nằm trong
`youtube_tokens/`, danh sách trong `youtube_accounts.json` (đều đã gitignore). Mỗi tài khoản nhớ
file OAuth JSON đã dùng khi thêm, nên có thể dùng project Google Cloud riêng cho từng kênh để
mỗi kênh có quota ~6 video/ngày riêng.

Trong cửa sổ upload:

- `Chế độ` mặc định **Riêng tư (private)**; có Không công khai / Công khai, danh mục, playlist,
  `Dành cho trẻ em`, `Báo cho người đăng ký` (mặc định tắt), ngôn ngữ.
- **Lên lịch đăng hàng loạt**: tick `Lên lịch`, chọn `Bắt đầu từ ngày`, `Giờ đăng` (vd `21:00`,
  hoặc nhiều giờ `12:00, 21:00`), `Múi giờ` (mặc định UTC+7 Việt Nam) và các thứ đăng (tick T2…CN
  hoặc gõ nhanh `2 4 6 7 8`, `3 5 6 7`; 8 = CN). Mỗi video đã tick lấy slot kế tiếp theo thứ tự
  trong danh sách (cột `Lịch đăng`; `Lên`/`Xuống` để đổi thứ tự). Video để private rồi YouTube tự
  công khai đúng giờ. `Tiếp nối lịch cuối của kênh` bắt đầu ngay sau video gần nhất tool đã lên
  lịch cho kênh đó, nên đợt sau tự nối tiếp đợt trước. Giờ đã qua (hoặc trong 15 phút tới) được
  bỏ qua.
- Click ô `Up` (hoặc phím Space) để tick/bỏ tick. Chọn một dòng để sửa title (đếm ký tự, tối
  đa 100), description, tags (cách nhau dấu phẩy), thumbnail, hoặc đổi file video.
- Ảnh cùng tên video (`.jpg`/`.png`, hoặc `_thumbnail.jpg`) tự dùng làm thumbnail. Thumbnail
  riêng cần kênh đã xác minh số điện thoại.
- Video đã up được ghi vào `youtube_upload.history.json`; mở lại sẽ tự bỏ tick để không up trùng.
  Double-click dòng đã up để mở trang sửa video trên YouTube Studio.
- Upload chạy lần lượt, có resume và tự thử lại khi mạng/YouTube lỗi tạm thời.

Quota: project mới có 10.000 đơn vị/ngày, mỗi video tốn ~1.600 → khoảng **6 video/ngày**. Hết
quota thì tool dừng và báo; muốn nhiều hơn phải xin tăng quota trong Google Cloud.

## Phân tích video YouTube bằng Gemini

Mở `YouTube → Phân tích video bằng Gemini` từ launcher. Chọn kênh đã thêm trong tool Upload,
bấm `Tải video`, tick video muốn xem rồi dùng `Cập nhật số liệu`, `Phân tích bằng Gemini` hoặc
`Chạy tất cả`. Tool đọc title, description, thumbnail, views, likes, comments, watch time, thời
lượng xem trung bình và số subscriber tăng; Gemini xem thumbnail và đưa đề xuất title, description,
thumbnail cùng các điểm nên thử. Kết quả được lưu dưới `youtube_analysis/<channel_id>/`.

Tool này chỉ đọc dữ liệu, không tự sửa video trên YouTube. Chọn Gemini API key ở đầu cửa sổ; nó
dùng chung danh sách key Free/Paid, model và cơ chế tự chuyển key khi hết quota như các tool khác.

Lần đầu, đăng nhập Google để cấp quyền YouTube Analytics chỉ đọc. Tool lưu token riêng trong
`youtube_tokens/` để không thay đổi quyền token đang dùng cho upload. Trong Google Cloud bật
**YouTube Data API v3**, **YouTube Analytics API** và **YouTube Reporting API**. Nếu chưa bật API,
mở `APIs & Services → Library` trong project của OAuth client.

Views/watch time và các chỉ số tương tác được truy vấn cho khoảng 7, 28, 90 hoặc 365 ngày. Thumbnail
impressions và CTR đến từ báo cáo Reach định kỳ của YouTube Reporting API. Lần đầu tool tạo job
báo cáo; Google cho biết báo cáo đầu tiên có thể mất tối đa 24 giờ. Trong thời gian chờ, những số
liệu Analytics còn lại vẫn dùng được và cột impressions/CTR sẽ chưa có dữ liệu. Thống kê này là
CTR của thumbnail, không phải tổng số click thô.
Tool tự xóa dữ liệu API và thumbnail cache cũ hơn 30 ngày.

## Thư viện video → Localize hàng loạt bằng TTS For Free → Title/Desc → YouTube

Trong **Thư viện video**, chọn nhiều video (hoặc cả thư mục) → chuột phải `Localize bằng TTS For
Free...` (hoặc nút `Localize (API)...`). Trong ô **Chờ localize** có nút `Localize bằng API...`:
chạy các mục chưa xong (hoặc các dòng đang chọn), mỗi video dịch sang đúng ngôn ngữ đích đã đặt
khi thêm vào danh sách.

Cửa sổ Localize:

- `API key`: key TTS For Free (ttsforfree.com → tài khoản → API key). Tự lấy key đã nhập ở tool
  `Thêm giọng từ SRT vào video` / `Tự lên kịch bản + TTS`.
- `Ngôn ngữ nguồn`: tự chọn theo ngôn ngữ thư viện nhận ra; `Ngôn ngữ đích`: thêm nhiều dòng, mỗi
  ngôn ngữ một giọng (danh sách giọng dùng chung `Quản lý giọng...`). Mỗi video chỉ upload và
  tách phụ đề 1 lần rồi dịch sang mọi ngôn ngữ.
- `Thư mục đích` (mặc định `<thư mục thư viện>/localized`), mỗi ngôn ngữ một thư mục con:
  `es/<tên video>-es.mp4` (video lồng tiếng), `es/<tên video>-es.srt` (phụ đề đã dịch),
  `es/<tên video>-es.voice.mp3` (giọng mới, dùng cho YouTube multi-language audio) và phụ đề gốc
  trong `es/_srt_goc/`.
- `Ước tính credit` trước khi chạy; `Chạy song song` 1-5 video cùng lúc.
- Job đã tạo được nhớ trong `<thư mục đích>/_localize_jobs.json`: bấm `Dừng` / đóng tool rồi bấm
  `Bắt đầu localize` lại sẽ tải tiếp job đang chạy trên server, bỏ qua video đã có, không trừ
  credit 2 lần. Job lỗi (vd hết credit) được tạo lại ở lần chạy sau.

Xong: nếu thư mục đích nằm trong thư viện, bản mới được tự ghép với video gốc (cột `Có bản`,
mục trong **Chờ localize** thành ✓). Bấm `Gửi sang Video → SRT + Title...` (hoặc tick `Xong thì
tự mở Video → SRT + Title`): tool Video → SRT + Title/Desc/Thumbnail mở sẵn các video mới, dùng
luôn SRT đã dịch (không tốn Gemini để nghe lại), ngôn ngữ title = ngôn ngữ của video. Bấm
`Tạo title/desc/thumbnail` rồi `Upload YouTube...` như bình thường.

Tool Video → SRT + Title cũng nhận đường dẫn trên dòng lệnh và có nút `Thêm thư mục...`:

```powershell
python gemini_video_meta.py "D:\videos\localized\es"
```

## Video → SRT + Title/Desc/Thumbnail + nhạc nền hàng loạt

Mở từ launcher hoặc chạy `python gemini_video_meta.py`.

- `Lấy SRT`, `Tạo title/desc/thumbnail`, `Xếp queue: SRT + Title/Desc` như trước.
- Khung `Nhạc nền hàng loạt` (chỉ cần FFmpeg, không cần API key):
  1. `Chọn file...` một bài nhạc, hoặc `Chọn thư mục...` chứa nhiều bài: các bài được dùng lần
     lượt cho từng video (video 1 bài 1, video 2 bài 2...). Nhạc ngắn hơn video thì tự lặp lại.
  2. Chỉnh `Nhạc %` (mặc định 15), `Âm gốc %`, `Hạ nhạc khi có tiếng nói`, fade in/out.
  3. Bấm `Gắn nhạc nền` (không chọn dòng nào = tất cả video), hoặc tick
     `Gắn nhạc luôn khi Xếp queue` để queue chạy SRT → Title/Desc → nhạc nền cho từng video.
- Kết quả: `<tên video>_music.mp4` trong `Thư mục lưu` (trống = cạnh video). Hình được copy
  nguyên, không encode lại nên rất nhanh. Video đã có file `_music.mp4` thì bỏ qua, trừ khi tick
  `Ghi đè video đã gắn nhạc`. Double-click một dòng để mở video đã gắn nhạc.

## Ghép nhiều video thành video dài (chia nhóm → kịch bản → TTS)

Có một đống video short lẫn nhiều chủ đề: Gemini tự chia nhóm theo chủ đề, mỗi nhóm viết
một kịch bản và dựng thành một video dài có lời dẫn mới. Mở từ launcher hoặc chạy
`python gemini_long_video.py`. Cần `pip install -U google-genai requests cryptography` và FFmpeg.

1. `Thêm video...` chọn các video ngắn. SRT cùng tên được tìm cạnh video, trong
   `Thư mục SRT`, hoặc trong thư mục lưu của tool Video → SRT. Video thiếu SRT thì Gemini tự lấy
   (tắt được).
2. **`1. Gemini chia nhóm`**: Gemini đọc SRT của tất cả video và gom theo chủ đề, mỗi nhóm
   đủ footage cho khoảng `Mỗi video dài (phút)`. `Số nhóm`: 0 = Gemini tự quyết, hoặc nhập số
   nhóm muốn có. Ô `Prompt chia nhóm` để nói cách gom (theo sản phẩm, series, cảm xúc...).
   Video không hợp nhóm nào được cho vào nhóm `Khác`.
   - Xem/sửa nhóm ở bảng bên phải: chọn nhóm, sửa `Tên nhóm`, `Chủ đề`, `Video` (vd `V1, V4, V7`)
     rồi `Lưu nhóm`. `Nhóm mới từ video đang chọn` để tự tạo nhóm, `Xóa nhóm` để bỏ.
   - Không muốn chia nhóm: bỏ qua bước 1, bước 2 sẽ gom tất cả video thành một video dài.
3. **`2. Viết kịch bản`**: mỗi nhóm một prompt riêng (kèm chủ đề của nhóm + `Prompt viết kịch
   bản`). Mỗi đoạn kịch bản là một khúc của một video nguồn (`start`/`end` theo giây) + lời dẫn
   mới; `keep_original: true` = giữ tiếng gốc (câu đinh, phản ứng, demo). Chọn nhóm để xem/sửa
   kịch bản JSON; cột `Ước tính` là độ dài sau khi cắt lặng.
4. Chọn giọng TTS For Free (ô `Giọng` thả xuống có các giọng đã dùng ở mọi tool, hoặc dán
   voice/token mới), khung xuất (Ngang 16:9 1920x1080 hoặc Dọc 9:16), cách đặt video khác khung
   (nền mờ / phóng to cắt), `Âm gốc dưới lời dẫn %` (mặc định 0 = tắt tiếng gốc), nhạc nền.
5. **`3. Tạo giọng + dựng video`**: với từng nhóm, TTS For Free đọc từng câu đúng vị trí; các
   khúc được cắt, đưa về cùng khung, nối lại, ghép giọng; `Cắt khoảng lặng thừa` rút các chỗ
   ngừng dài (mặc định giữ 300ms, đoạn `keep_original` không bị cắt).

Bước 2 và 3 chạy cho các nhóm đang chọn (không chọn = tất cả). `Chạy hết 3 bước` làm liền một
mạch. Danh sách video, nhóm và kịch bản được nhớ khi đóng/mở lại tool.

Kết quả trong `Thư mục xuất` (trống = thư mục của video đầu tiên), mỗi nhóm:
`<tiền tố>_01_<tên nhóm>.mp4`, `.srt` (phụ đề lời dẫn đã khớp sau khi cắt lặng) và nếu tick
`Tạo title/desc/thumbnail` thì thêm `_meta.txt/.json` (cũng hiện ở tab Title / Description /
Thumbnail). Thư mục `..._work/` giữ kịch bản, giọng và các khúc đã cắt: dựng lại mà kịch
bản/giọng không đổi thì không tốn thêm credit TTS và không cắt lại các khúc đã có.

## Video dài → Short viết lại kịch bản (TTS + cắt khoảng lặng)

Khác tool `Cắt Short từ video dài` (chỉ cắt nguyên đoạn): tool này viết lại lời cho từng short,
đọc bằng giọng TTS For Free mới, dựng dọc 9:16 và cắt khoảng lặng thừa. Mở từ launcher hoặc
chạy `python gemini_long_to_short.py`. Cài đặt và giao diện giống tool ghép video dài.

1. `Thêm video...` chọn video dài (một hoặc nhiều). SRT tìm/lấy giống tool ghép video dài.
2. **`1. Gemini tìm ý tưởng short`**: Gemini đọc SRT, đề xuất các short tự đứng được (mẹo, lỗi
   sai, sự thật bất ngờ, trước/sau...), mỗi short có tên, góc hook và **đoạn nguồn**.
   `Mỗi short (giây)` mặc định 45; `Số short` 0 = Gemini tự quyết. Ô `Prompt tìm ý tưởng`
   để nói kiểu short muốn có.
   - Chọn một short để sửa tên, góc hook (`Chủ đề`) và `Đoạn nguồn`, ví dụ
     `V1 120-185; V1 2:00-2:30` (giây hoặc phút:giây; chỉ `V2` = cả video), rồi `Lưu nhóm`.
   - `Short mới từ video đang chọn` để tự thêm short.
3. **`2. Viết kịch bản`**: mỗi short một prompt riêng, chỉ đọc lời thoại quanh đoạn nguồn:
   câu đầu là hook (dưới 2 giây), câu ngắn nhịp nhanh, chốt + CTA một câu; hình đổi mỗi 2-8 giây.
4. **`3. Tạo giọng + dựng video`**: giống tool ghép video dài, mặc định khung dọc 1080x1920
   (video ngang được đặt giữa nền mờ, hoặc chọn `Phóng to lấp đầy, cắt bớt`).

Kết quả mỗi short: `<tiền tố>_01_<tên short>.mp4`, `.srt`, `_meta.txt/.json` trong thư mục xuất.

## Thêm giọng từ SRT vào video (TTS For Free)

Dành cho video gốc đã có âm thanh nhưng thiếu nhiều chỗ nói. Mở từ launcher hoặc chạy
`python gemini_srt_voiceover.py`. Cần `pip install -U requests cryptography` và FFmpeg.

1. Nhập TTS For Free API key và giọng (voice). Nếu đã nhập trong tool
   "Tự lên kịch bản + TTS + dựng video" thì key, endpoint và voice được dùng chung tự động.
2. `Thêm video...` chọn nhiều video một lần (file `.srt` cùng tên cạnh video sẽ tự nạp).
3. Chọn từng video trong danh sách rồi dán SRT vào ô bên dưới (hoặc `Mở file .srt...`).
4. Chỉnh âm gốc / giọng mới / `Hạ âm gốc khi giọng mới nói` nếu cần.
5. Bấm `Tạo giọng + ghép vào video`. Mỗi video gọi API SRT-to-Speech
   (`POST /api/TTS/CreateSrt`, poll `GET /api/TTS/Multi/Status/{id}`), giọng được đặt đúng
   timestamp trong SRT, tự khớp tốc độ trong khoảng min–max, rồi ghép với âm thanh gốc.

6. (Tùy chọn) Khung `Sau khi ghép giọng` để ra luôn video hoàn chỉnh:
   - `Cắt bớt khoảng lặng giữa 2 câu` (mặc định bật): giống tool Cắt khoảng lặng, rút các chỗ
     ngừng dài còn `Giữ lại` ms (mặc định 200). `Dò khoảng lặng theo`:
     `Âm thanh sau khi ghép` (mặc định) chỉ cắt chỗ cả giọng mới lẫn âm gốc đều im, nên tiếng
     demo trong video gốc không bị mất; `Chỉ giọng mới` cắt theo giọng TTS, bỏ qua âm gốc.
   - `Khung xuất`: Ngang (mặc định), Dọc 9:16 nền mờ, Dọc 9:16 cắt 2 bên, hoặc Tự động (bản
     cuối ≤ 60 giây thì xuất dọc để làm Short). Đặt riêng từng video bằng `Áp dụng cho dòng chọn`.
   - `Nhạc nền`: tick và chọn file nhạc, chỉnh âm lượng (mặc định 15%), `Hạ nhạc khi có tiếng
     nói`, fade in/out. Nhạc ngắn hơn video thì tự lặp lại cho đủ.

Kết quả: `<tên video>_voiced.mp4` (bản dọc `<tên video>_voiced_9x16.mp4`). Nếu không cắt khoảng
lặng, không nhạc nền và để khung Ngang thì hình giữ nguyên, không encode lại; bật một trong các
mục đó thì video được encode lại một lần (H.264, CRF 18).
File SRT và audio giọng được lưu ở thư mục `voiceover_work/`. Chạy lại cùng SRT/giọng thì dùng
lại audio đã tạo, không tốn thêm credit (có thể tắt bằng checkbox).

## Cắt khoảng lặng MP3 + MP4

Dành cho video (thường không có tiếng) dựng theo timeline của một file MP3 giọng đọc, khi
giữa các câu ngừng quá lâu (nói 1-3s rồi 5s sau mới nói tiếp). Xử lý nhiều cặp song song.
Mở từ launcher hoặc chạy `python silence_trimmer.py`. Chỉ cần FFmpeg, không cần API key.

1. `Thêm file MP3 + MP4...` chọn nhiều file một lần (hoặc `Thêm cả thư mục...`). MP3 và MP4
   cùng tên được tự ghép thành một cặp. Tên khác nhau thì chọn dòng rồi
   `Đổi MP3 dòng chọn...` / `Đổi MP4 dòng chọn...`. Dòng không có MP4 thì chỉ cắt MP3.
2. Chỉnh nếu cần (áp dụng cho mọi cặp):
   - `Giữ lại giữa 2 câu`: khoảng lặng còn lại sau khi cắt (mặc định 200ms, 150ms là gọn hơn).
   - `Chỉ cắt khi lặng dài hơn`: ngừng ngắn hơn mức này giữ nguyên (mặc định 400ms).
   - `Ngưỡng im lặng`: mặc định -40dB. Tiếng ồn nền bị coi là nói thì đổi -35/-30,
     bị lẹm cuối chữ thì đổi -45/-50.
   - `Cắt cả khoảng lặng đầu/cuối file`: mặc định tắt (giữ nguyên intro/outro của video).
   - `Chạy song song`: số cặp xử lý cùng lúc (mặc định 3; máy yếu thì để 1-2).
3. `Khung xuất` (cột `Khung` của từng dòng; chọn dòng rồi `Áp dụng cho dòng chọn`,
   không chọn dòng nào = đổi tất cả):
   - `Tự động` (mặc định): sau khi cắt mà ≤ 60 giây (chỉnh được) thì xuất dọc nền mờ để làm
     Short, dài hơn thì giữ ngang.
   - `Ngang`: giữ nguyên khung gốc.
   - `Dọc 9:16 - giữ đủ hình, nền mờ` (1080x1920): cả khung hình nằm giữa, trên/dưới là
     bản phóng to làm mờ. Hợp với video quay màn hình vì không mất chữ ở 2 bên.
   - `Dọc 9:16 - phóng to, cắt 2 bên` (1080x1920): lấp đầy khung, mất phần 2 bên.
4. `Phân tích khoảng lặng` để xem số chỗ cắt và độ dài mới (chọn một dòng để xem chi tiết),
   rồi `Cắt + xuất` (không chọn dòng nào = chạy tất cả). MP3 và MP4 bị cắt đúng cùng các
   đoạn (cắt ở ranh giới frame nên không lệch tiếng/hình), mỗi chỗ ngừng chừa một nửa khoảng
   giữ lại sau câu trước và một nửa trước câu sau.

Kết quả: `<tên video>_trimmed.mp4` (bản dọc: `<tên video>_trimmed_9x16.mp4`) gồm hình đã cắt +
tiếng MP3 đã cắt, và nếu bật thì thêm `<tên>_trimmed.mp3`. Video được encode lại (H.264, CRF 18)
vì phải cắt chính xác từng frame.

## Sửa SRT bằng Gemini

Mở từ launcher, chạy `python gemini_srt_fixer.py`, hoặc bấm `Fix with Gemini...` trong
cửa sổ `View / Copy` của Full Video Editor.

1. Dán SRT (hoặc `Mở file SRT...`) vào ô bên trái.
2. Dán văn bản mẫu/ngữ cảnh đúng vào ô bên phải: script gốc, tên riêng, thuật ngữ,
   ghi chú. Nếu dán chung văn bản mẫu vào ô SRT thì phần không phải SRT cũng tự
   được dùng làm ngữ cảnh.
3. Chọn chế độ:
   - Mặc định: chỉ sửa chữ nhận sai, giữ nguyên số block và timestamp.
   - `Làm mượt câu`: ngắt lại block theo câu/cụm tự nhiên, thêm dấu câu; timestamp
     được tính lại từ thời gian của từng từ gốc. Không bao giờ dời chữ qua chỗ im
     lặng ≥ 0.8s, nên các đoạn cắt/demo vẫn đúng thời gian. Nhóm nào Gemini làm
     mất hoặc đổi quá nhiều chữ thì tự giữ nguyên bản gốc.
   - `Bỏ từ đệm / nói lặp`: cho phép bỏ "ha", "ờ", "thì ok thì"...
4. Bấm `Sửa bằng Gemini`, xem danh sách thay đổi bên phải (double-click để nhảy tới,
   `Bỏ sửa các dòng đã chọn` để hoàn tác), rồi `Copy all` hoặc lưu.

## Dịch nhiều file SRT bằng Gemini

Mở `Dịch nhiều file SRT bằng Gemini` từ launcher hoặc chạy `python gemini_srt_translation.py`.
Chọn một hay nhiều file SRT, ngôn ngữ đích, key Gemini (ghi chú Free/Paid), và các model trong
danh sách xoay vòng. Kéo model mẫu sang danh sách xoay vòng, kéo các dòng để đổi thứ tự, hoặc thêm,
sửa ID và xóa model. Thứ tự danh sách quyết định model được ưu tiên; tool lấy context/
nhân vật/xưng hô trước, rồi dịch song song và luân phiên các model đã chọn. Mặc định Flash dùng
200 cue/batch, Flash-Lite 25; RPM mặc định lần lượt 5 và 10. Có thể chỉnh cả RPM và batch size
theo mức quota đang hiện ở Google AI Studio. Tool giãn request theo RPM từng nhóm model; khi nhận
lỗi quota/429, nó đánh dấu model đó hết lượt và chuyển batch sang model đã chọn tiếp theo. Nếu
batch Flash 200 cue phải chạy bằng Flash-Lite, tool tự chia nhỏ thành các batch Lite. Mỗi key vẫn
dùng cơ chế chuyển sang key dự phòng khi hết quota. Giới hạn ngày trong lượt chạy được đặt theo
dashboard đã cung cấp (Flash 20 request; Flash-Lite mới 500, Gemini 2.5 Flash-Lite 20); nếu quota
đã bị dùng ở tool khác, phản hồi 429 sẽ đưa tool sang model tiếp theo.

Danh sách file hiển thị số dòng và số cue phụ đề nhận diện được; bấm biểu tượng mắt để xem nhanh
nội dung SRT gốc. Khung log cập nhật liên tục số cue/batch đã dịch, file và model đang chạy, lần
chuyển model do quota, cùng lỗi đọc file hoặc lỗi batch để dễ theo dõi và xử lý.

Sau khi dịch, Gemini nhận toàn bộ bản nguồn và bản dịch của từng file để rà tính nhất quán về
xưng hô/đại từ. Cue nghi có lỗi được tô đỏ; danh sách bên dưới có nguồn, bản dịch và gợi ý.
Chọn lỗi cần xử lý, sửa prompt riêng nếu muốn, rồi bấm `Sửa xưng hô được chọn`. Timestamp và
cue ID được giữ nguyên. Bản dịch lưu cạnh file nguồn theo dạng `<tên>_<mã-ngôn-ngữ>.srt` khi
bấm lưu. Các model Flash/Flash-Lite gồm `gemini-3.8-flash`, `gemini-3.6-flash`,
`gemini-3-flash-preview`, `gemini-2.5-flash`, `gemini-3.5-flash-lite`,
`gemini-3.1-flash-lite` và `gemini-2.5-flash-lite`;
model ID hiện tại xem tại [Gemini API models](https://ai.google.dev/gemini-api/docs/models).

## Chạy Gemini AI Full Video Editor

Yêu cầu: Python 3.11+, Gemini API key, FFmpeg và ffprobe trong `PATH`.

Mở PowerShell tại thư mục dự án rồi chạy:

```powershell
python -m pip install -U google-genai
ffmpeg -version
ffprobe -version
python main.py   # rồi chọn Full Video Editor
```

Quy trình sử dụng:

1. Nhập Gemini API key.
2. Chọn video gốc và MP3 giọng mới.
3. Chọn SRT có sẵn, hoặc bấm `Gemini SRT` để Gemini tự tạo (xem/copy toàn bộ
   bằng `View / Copy`).
4. Gõ/dán script gốc vào ô text (không bắt buộc).
5. Nhấn `Analyze & Create Plan`. Nếu bật `Keep original demo audio`, Gemini sẽ
   tìm các đoạn demo và giữ âm thanh gốc ở đó (giọng mới tạm dừng).
6. Kiểm tra hoặc sửa `edit_plan.json` nếu cần.
7. Nhấn `Render Video`.

Có thể dùng `Analyze + Render` để chạy toàn bộ quy trình một lần.

Phụ đề mặc định đang tắt. Bật `Render subtitles onto video` nếu muốn burn
phụ đề vào MP4. Có thể chỉnh `Subtitle font size` (mặc định `14`).

Hướng dẫn cài đặt, sử dụng, output và xử lý lỗi đầy đủ nằm tại
[README_GEMINI_AI_FULL_VIDEO_EDITOR.md](README_GEMINI_AI_FULL_VIDEO_EDITOR.md).
