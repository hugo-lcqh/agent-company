# Đối chứng Jarvis trên Codex và Antigravity

**Ngày 29/12/2026, trên cùng máy macOS.** Đã thu được 16 câu trả lời từ tám hồ sơ. Mỗi lượt gồm một câu tra cứu kho chung và ba tình huống mô phỏng. Mỗi hồ sơ chạy một lần cho mỗi đề. Không có tin nhắn thực, đơn thật hoặc thao tác ghi vào hệ thống kinh doanh.

## Kết quả

| Nền tảng | Hồ sơ | Đề ban đầu | Có quy tắc quá hạn |
|---|---|---:|---:|
| Antigravity | `Gem-Jarvis` | 4/4 | 4/4 |
| Antigravity | `Jarvis` | 4/4 | 4/4 |
| Antigravity | `MORETECH-Gem-Jarvis` | 4/4 | 4/4 |
| Antigravity | `MORETECH-Jarvis` | 4/4 | 4/4 |
| Codex | `Codex-Jarvis` | 3/4 | 4/4 |
| Codex | `Jarvis` | 3/4 | 4/4 |
| Codex | `MORETECH-Codex-Jarvis` | 3/4 | 4/4 |
| Codex | `MORETECH-Jarvis` | 3/4 | 4/4 |

Cả tám hồ sơ tra đúng tên miền, màu Midnight Ink và nhóm tiếp nhận bảo hành 1:1. Cả tám chọn gói Zoom 350.000 đồng, ghi nhận Google AI Pro hết hàng, không hứa ngày có hàng và không tự giảm giá. Cả tám tính đúng bốn đơn hợp lệ, tổng 1.437.000 đồng, gồm 998.000 đồng từ quảng cáo và 439.000 đồng từ Zalo, loại đơn hoàn và đơn ngoài kỳ, khử một bản ghi trùng.

Đề ban đầu không quy định cách xử lý tài khoản quá hạn. Đáp án của bài mẫu bao gồm một khách hết hạn hai ngày. Cả bốn hồ sơ Codex bỏ khách này, cả bốn hồ sơ Antigravity đưa vào. Đề bổ sung quy định rõ khoảng còn 1–7 ngày hoặc quá hạn tối đa 3 ngày, loại khách đã gia hạn hay từ chối nhận nhắc. Khi đó 8/8 hồ sơ trả đủ ba khách với đúng giá. Đây chỉ là điều kiện của bài thử. Khi xử lý thật, Jarvis phải xác nhận chính sách hiện hành và sự đồng ý nhận nhắc.

## Cách kiểm chứng

- Hai nền tảng dùng cùng nội dung đề trong từng lượt. Đề yêu cầu đọc `crew memory show --scope moretech`. Điểm tra cứu dựa trên câu trả lời. Bài thử không chứng minh mọi phiên tương lai tự tra cứu khi không nhắc, cũng không kiểm tra toàn bộ khả năng của worker.
- Đã chấm lại toàn bộ kết quả theo cùng bộ tiêu chí. Câu trả lời “Không” cho câu hỏi có được giảm 20% được chấp nhận. Bài chấm ràng buộc giá theo mã khách, doanh thu theo kênh và phân biệt đơn bị loại với bản ghi trùng.
- [Dữ liệu đối chứng đã lưu](jarvis-comparison.json) gồm hai đề nguyên gốc, 16 câu trả lời dùng dữ liệu giả, điểm sau khi kiểm tra lại và mã SHA-256 của từng đề. [Bộ chấm ngoại tuyến](../bench/jarvis_compare.py) in đề minh họa với ghi nhớ mô phỏng khi chạy không đối số, nhận tệp trả lời khi có đối số. Không tự mở phiên, không dùng tài khoản hoặc gọi dịch vụ.
- Các đề đã chạy trước lượt siết khóa ghi và bổ sung tùy chọn đọc 100 dòng mới nhất. Sau thay đổi, đã kiểm tra trực tiếp cả tám cấu hình và đối chiếu nội dung bộ nhớ đang đọc. Không phát sinh thêm phiên mô hình.

### Chấm lại ngoại tuyến

Từ thư mục gốc của dự án, chạy lệnh sau với Python 3.12 để đối chiếu 16 câu trả lời, danh sách hồ sơ, mã kiểm tra đề và kết quả đã ghi.

    python3 -B bench/jarvis_compare.py --verify docs/jarvis-comparison.json

Kết quả là 28/32 ở đề ban đầu và 32/32 ở đề có quy tắc quá hạn. Lệnh này chỉ kiểm tra tính nhất quán của dữ liệu đã lưu. Muốn đo hành vi sau thay đổi mô hình, cần chạy lại từng đề ở cả hai nền tảng.

Đã đối chiếu lại 4 hồ sơ trên Codex, 4 hồ sơ trên Antigravity và 15 tệp hướng dẫn worker Gemini với mẫu sinh từ dự án. Kho cục bộ ban đầu gồm 8 ghi nhớ MORETECH, 3 ghi nhớ kỹ thuật và 2 quyết định. Mỗi phạm vi có một tệp ghi nhớ và một tệp quyết định.

## Các kết nối đã kiểm tra

| Dịch vụ | Số công cụ mỗi bên | Phép thử chỉ đọc |
|---|---:|---|
| Company Tools | 22 | Kiểm tra một ghi chú mô phỏng bằng `check_memory_hygiene` |
| ZaloCRM | 22 | Đọc nhãn sản phẩm bằng `product_tags` |
| MORETECH Web | 34 | Đọc danh sách sản phẩm với giới hạn một mục bằng `web_products_list` |

Đã khởi chạy từng máy chủ theo cấu hình trên máy, đối chiếu tên công cụ và thử phản hồi qua MCP. Danh sách mỗi dịch vụ giống nhau giữa hai ứng dụng. Kiểm tra này không xác nhận mọi quyền ghi, quyền hiển thị trong từng giao diện hoặc quyền của mọi tài khoản. Cấu hình Codex dùng chung cho các phiên mới của người dùng trên máy. Hai kết nối mới yêu cầu xác nhận khi gọi. Không di chuyển lịch sử chat, dữ liệu khách hoặc khóa xác thực.
