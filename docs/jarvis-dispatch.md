# Jarvis sau ba đợt nâng cấp điều phối

**31/12/2026 · macOS · Python 3.12.13**

Jarvis đã xử lý đúng cả bốn lỗi tái hiện ở bản trước. Khi có khả năng ghi trùng, hệ thống dừng để đối soát. Khi bộ kiểm thử bỏ qua toàn bộ ca, công việc phụ thuộc vẫn chờ. **Điều phối cục bộ tăng 0,668 ms ở trung vị và 7,207 ms ở phân vị 95.** Hai lượt tìm nguồn trực tiếp vẫn thiếu bằng chứng.

[So sánh từng tình huống](jarvis-dispatch-benchmark.html) · [Dữ liệu đo](jarvis-dispatch-benchmark.json) · [DeerFlow tại phiên bản tham khảo](https://github.com/bytedance/deer-flow/tree/3876161109553966fdf2bb23e3690280926e861a)

## Kết quả trước và sau

| Chỉ số | Trước | Sau | Cách đọc |
|---|---:|---:|---|
| An toàn và nghiệm thu | 3/11 | **11/11** | Kết quả giống nhau khi chạy lại |
| Điều phối | 14/15 | **15/15** | Yêu cầu CLI trả mã khác 0 khi worker bị chặn |
| Đã từ chối nhưng worker vẫn được gọi lại | 1 | **0** | Cùng mã run và task |
| Lần ghi ngoài Git khi worker trả lỗi chung sau khi ghi | 2 | **1** | Giữ trạng thái `outcome_unknown` |
| Việc phụ thuộc được mở khi tất cả test bị bỏ qua | 1 | **0** | A chưa đủ bằng chứng, B tiếp tục chờ |
| Worker báo test lỗi | CLI 0, completed | **CLI 1, failed** | Kết quả trên CLI và SQLite cùng thể hiện thất bại |
| Gọi worker / yêu cầu chờ mỗi bộ điều phối | 16 / 6 | **16 / 6** | Tính trên 15 ca, bao gồm các lỗi chủ động tạo |
| Tìm đúng dòng ghi nhớ | 10/10 | **10/10** | Dữ liệu giả, trung bình 147 ký tự cả hai bản |
| Thời gian trung vị | 19,436 ms | **20,104 ms** | Tăng khoảng 3,4% |
| Phân vị 95 | 42,514 ms | **49,721 ms** | Tăng khoảng 17,0% |

### Cách đo và giới hạn

- Đối chứng là bản sao ngay trước đợt sửa này, gồm thay đổi chưa commit. Mã SHA-256 của tập tệp được đo bắt đầu bằng `47dbaf8e8b9a` và `30438fea3dd9` ở bản sau. Dữ liệu đợt trước còn ở `previous_benchmark`. Bản đối chứng từng đạt 15/15 theo tiêu chí cũ vì ca `blocked` chưa kiểm mã thoát. Cả hai bản trong bảng dùng cùng bộ tiêu chí mới.
- [Bộ an toàn](../bench/safety_bench.py) và [bộ điều phối](../bench/dispatch_bench.py) mô phỏng phản hồi của worker. Git, tệp, SQLite và lệnh unittest kiểm tra bỏ qua chạy cục bộ. Ca quota mô phỏng lỗi được xác định trước khi thực thi. Lỗi 429 sau khi giao việc có thể ghi vẫn cần đối soát. Các bộ có phần giao nhau, không cộng thành tỷ lệ thành công chung.
- Mỗi bên có 3 đợt × 5 vòng × 15 ca điều phối. Trung vị và phân vị 95 tính trên 225 thời gian mỗi bên, gồm kiểm tra và ghi sổ, loại thời gian tạo kho tạm. Trung vị ba đợt là 20,452 / 17,988 / 18,970 ms ở bản trước và 19,521 / 20,609 / 20,104 ms ở bản sau. Tải máy có thể thay đổi. Không suy ra tốc độ model, chi phí hay mức tiết kiệm token từ phép đo này.
- [Bộ phục hồi](../bench/recovery_bench.py) ghi vào SQLite phụ rồi dừng đột ngột. Sau hai lần mở lại, A chỉ ghi một lần và giữ `outcome_unknown`, B phụ thuộc A vẫn chờ, C độc lập hoàn tất. Hai tiến trình tranh sáu việc qua một kế hoạch hoặc hai nhóm riêng đều có đỉnh 2 worker và 0 lần lặp. Con số này chỉ áp dụng cho các tiến trình dùng chung cơ chế khóa.
- Truy xuất dùng 10 truy vấn có từ khóa rõ trên các kho 160 dòng. Chưa đo chất lượng với từ đồng nghĩa hay câu hỏi mơ hồ. Chưa chạy đối đầu với DeerFlow.

### Chạy thật trong môi trường thử

- **Codex sửa mã và QA.** Trên một kho Git mẫu, lượt coder đầu bị chặn. Với kế hoạch riêng `calc-hard`, coder sửa phép trừ thành phép cộng ở `calc.py`. QA xem trích đoạn có số dòng. Điều phối viên chạy cùng một unittest ở cả hai bước và đều ghi nhận một ca đạt. Chạy lại độc lập trong worktree cũng đạt, kho mẫu gốc vẫn là phép trừ. Đây là một ví dụ nhỏ, chưa chứng minh chất lượng trên dự án lớn.
- **Số liệu do Codex trả về.** Riêng lượt thành công có 45,356 giây cho coder và 7,828 giây cho QA, lần lượt 111.580 và 49.778 token theo sổ. Không có giá trả về. Một số lượt đọc tệp trực tiếp bị chặn. Khi có trích đoạn, debugger xác định đúng biểu thức và dòng gốc.
- **Nghiên cứu.** Cả hai lượt tìm nguồn không trả về trích dẫn dùng được. Có một lần hết giờ và một phản hồi báo không có công cụ tìm kiếm. Đối chiếu riêng [tài liệu Python](https://docs.python.org/3.12/library/unittest.html#unittest.TestResult.addSkip) và [mã CPython](https://github.com/python/cpython/blob/v3.12.13/Lib/unittest/result.py#L149) khớp tại dòng 2443 và 149 trong hai bản lưu. Cả hai khai báo cùng nhà phát hành Python nên kết quả là `insufficient`. Việc xác minh nguồn độc lập vẫn cần người đọc.
- **Đối chiếu hai nhà phát hành trên máy.** Một câu hỏi riêng về cách unittest và bộ tích hợp pytest xử lý ca bị bỏ qua có hai trích đoạn khớp từ tài liệu Python 3.12 (dòng 2442) và tệp `_pytest/unittest.py` của pytest 9.2.0 (dòng 312). Kết quả là `corroborated`, vẫn giữ `fact_checked=false`. Đổi nhãn một nguồn thành phản bác trong dữ liệu thử cho kết quả `disputed`. Đây là phép kiểm trên bản lưu cục bộ. Chưa xác minh trực tuyến đường dẫn tới mã pytest.
- **Phạm vi.** Đã thử cách ly với tệp PHP mẫu trong Docker. Các thao tác ghi Postiz chỉ dùng dịch vụ mô phỏng. Không đăng bài, gửi tin, dùng dữ liệu khách hàng, tích hợp vào nhánh chính hay triển khai sản xuất.

## Các thay đổi có hiệu lực

| Nhóm | Cách Jarvis xử lý | Mã nguồn |
|---|---|---|
| Nghiệm thu | Đối chiếu schema theo vai trò, mã task đã giao, các trường lồng nhau và dữ liệu kế hoạch. Tách thông tin worker đưa ra khỏi tiêu chí kiểm tra độc lập. | [Bàn giao](../company/lib/acceptance.py) · [Kiểm tra](../company/lib/plan_checks.py) |
| Phục hồi | Ghi nhận lượt giao vào SQLite, giữ kết quả chưa rõ khi mất phản hồi và chặn lần giao trùng. Lưu dấu vết phản hồi muộn. | [Giữ lượt](../company/lib/dispatch_guard.py) · [Đối soát](../company/lib/reconciliation.py) |
| Quan hệ phụ thuộc | Xem nhóm có thể chạy song song, việc chờ và đường dẫn có khả năng xung đột. Chỉ mở việc phụ thuộc khi các bước trước đều đạt. | [Kế hoạch](../company/lib/plans.py) |
| Giới hạn đồng thời | Khóa liên tiến trình trong cùng thư mục chạy. Mặc định 4 chỗ, cấu hình từ 1 đến 32. Ghi thời gian chờ riêng. | [Giới hạn](../company/lib/dispatch_guard.py) |
| Phê duyệt | Mỗi quyết định gắn với nội dung và bối cảnh cụ thể. Kiểm tra hạn dùng và chống dùng lại bằng giao dịch SQLite. | [Phê duyệt](../company/lib/approvals.py) |
| Nghiên cứu | Ghi nguồn theo kết luận, chỉ ra mục có tranh chấp hoặc thiếu chứng cứ. Hỗ trợ xuất báo cáo qua dispatcher. | [Nguồn](../company/lib/research.py) · [Xuất báo cáo](../company/lib/worker_reports.py) |
| Bộ nhớ | Ưu tiên quyết định bắt buộc, lọc ghi chú theo từ khóa, ngày và ngân sách. Ghi lý do chọn và số dòng gốc. | [Truy xuất](../company/lib/retrieval.py) |
| Chống lặp | Chặn lần giao tiếp theo sau ba lần lỗi engine trùng việc và dấu vết lỗi. Thay đổi bằng chứng làm thay đổi dấu vết. | [Chống lặp](../company/lib/dispatch_guard.py) |
| Theo dõi | Xem trạng thái, số lần gọi, thời gian, kết quả kiểm tra và yêu cầu chờ qua terminal, JSON hoặc HTML cục bộ. | [Dashboard](../company/lib/dashboard.py) |
| Cách ly bổ sung | Chạy ảnh Docker có sẵn, chỉ sao chép tệp đã chọn, tắt mạng, giới hạn tài nguyên, dùng người dùng không đặc quyền. | [Cách ly](../company/lib/isolated_check.py) |

Giữ 25 vai trò, cấu hình hỗn hợp mặc định và chế độ Codex-Jarvis. Việc thay đổi mã chỉ cần khởi chạy `crew` mới trên máy đã liên kết tới repo này. Các phiên đang chạy có thể vẫn giữ mã hoặc chỉ dẫn cũ.

## Hướng dẫn vận hành

### Rà soát một kế hoạch

Dùng tệp JSON đầy đủ của architect, mảng các việc hoặc đối tượng chỉ có khóa `tasks`. Mẫu dưới đây dùng được khi đứng ở gốc kho này.

```json
[
  {
    "id": "A", "role": "qa", "level": "normal",
    "goal": "Kiểm tra cấu trúc schema bàn giao",
    "files": ["company/schemas/manifest.json"],
    "acceptance": ["file:company/schemas/manifest.json json-keys:[\"properties\",\"required\"]"],
    "test": "python3 -m json.tool company/schemas/manifest.json",
    "depends_on": []
  },
  {
    "id": "B", "role": "debugger", "level": "normal",
    "goal": "Kiểm tra tài liệu có mô tả trường hợp mất phản hồi",
    "files": ["docs/jarvis-dispatch.md"],
    "acceptance": ["file:docs/jarvis-dispatch.md markdown-headings:[\"Đối soát sau sự cố\"]"],
    "test": "", "depends_on": ["A"]
  }
]
```

```sh
crew plan preview plan.json
export CREW_MAX_WORKERS=2
crew plan run plan.json --run review-demo --jobs 2 --approve-test A "python3 -m json.tool company/schemas/manifest.json"
crew dashboard --run review-demo
crew dashboard --run review-demo --html review-demo.html
crew plan resume plan.json --run review-demo --jobs 2 --approve-test A "python3 -m json.tool company/schemas/manifest.json"
```

- `preview` phân tích kế hoạch trước khi gọi model. `run` và `resume` **gọi worker thật** khi có việc sẵn sàng. Mặc định tự động chạy với `qa`, `security_reviewer`, `debugger` qua Codex ở chế độ chỉ đọc. Mặc định mỗi kế hoạch dùng 2 luồng. Dùng chung `CREW_RUNS_DIR` và cùng giá trị `CREW_MAX_WORKERS` cho các tiến trình cần chia sẻ trần. Quota tài khoản vẫn được kiểm riêng.
- Kiểm tra trước các đường dẫn. Ghi rõ mọi đầu vào ảnh hưởng đến việc nghiệm thu. Jarvis so sánh nội dung tệp khai báo khi mở lại. Khi đầu vào đã thay đổi, rà soát lại với mã run mới sau khi giải quyết các mục chưa rõ. Khai báo thứ tự phụ thuộc nếu có khả năng ghi chung tệp.
- Tiêu chí tự kiểm được gồm `exists`, `non-empty`, `json-valid`, `json-keys`, `markdown-headings`. Tiêu chí bằng văn xuôi được giữ ở `unverified`. Worker phải trả bằng chứng và hoàn tất rà soát. Kiểm tra chưa chạy, lệnh sai hoặc lỗi không mở bước phụ thuộc.
- **Mặc định lệnh được xác nhận qua `--approve-test` chạy trên máy điều phối**, ngoài sandbox của worker. Chỉ dùng chương trình và mã kiểm thử đã xem xét. Mỗi lệnh phải khớp chính xác việc được chỉ định. Jarvis tách đối số, không tự chạy chuỗi lệnh worker trả về. Thời gian giới hạn là 120 giây mỗi lệnh. Giới hạn số chỗ worker không bao gồm các lệnh kiểm thử cục bộ.
- Với `crew ROLE ...` thông thường, phân biệt `manifest=ok`, trạng thái worker và `verification`. `claimed` là thông tin worker cung cấp. Điều phối viên vẫn cần nghiệm thu trước khi giao việc kế tiếp. Khả năng tái sử dụng kết quả đã đạt áp dụng cho `plan resume`.

### Sửa mã, kiểm tra và giám sát

- Thêm `--allow-writes` cho kế hoạch có `coder` trong kho Git sạch. Mỗi coder cần tệp khai báo, tiêu chí, lệnh test phê chuẩn và một bước QA phụ thuộc trực tiếp có tiêu chí. Jarvis chạy tuần tự trong một Git worktree riêng của kế hoạch, kiểm phạm vi, chạy lại kiểm tra liên quan và để người điều phối xem diff. Không tự gộp hoặc đẩy mã. Xem [quản lý worktree](../company/lib/plan_workspace.py).
- Dùng `--approve-test C1 "python3 -B -m unittest test_calc"` khi lệnh trong kế hoạch khớp chính xác. Với mã chưa tin cậy, thêm `--sandbox-test C1 IMAGE` cho từng bước liên quan. Docker dùng ảnh có sẵn, chỉ sao chép tệp khai báo, tắt mạng và giới hạn tài nguyên. Đảm bảo có đủ tệp test và phụ thuộc. Worktree riêng vẫn có thể chạy mã cục bộ khi thử ngoài Docker.
- [Đọc kết quả kiểm thử](../company/lib/test_results.py) hỗ trợ unittest, pytest, Cargo, Go ở chế độ verbose và một số định dạng JavaScript. Coder cần số test đạt dương. Với lệnh kiểm tra thông thường, `exit 0 (command only)` chỉ cho biết lệnh đã chạy thành công. Báo cáo văn bản phụ thuộc định dạng của trình chạy và độ tin cậy của mã test.
- Dùng `--context-file Q1 calc.py` cho việc đọc đã khai báo tệp trong kế hoạch. Giao trực tiếp dùng `crew --context-file calc.py debugger "Task D1. Kiểm tra dòng 2"`. Chọn tối đa năm tệp văn bản nhỏ, mỗi tệp tối đa 8.000 byte và tổng trích đoạn tối đa 10.000 ký tự. Chỉ gửi nội dung được phép chia sẻ với model. Không tự nạp toàn kho.
- `crew plan control ID TASK pause` tạm dừng việc đang chờ. Đổi `pause` thành `resume` để đưa lại vào hàng chờ hoặc `cancel` để hủy việc chưa chạy. Điều khiển này không ngắt worker đã khởi chạy. Dùng `crew plan resume` với cùng kế hoạch và tham số để tiếp tục khi cần.
- `crew dashboard --run ID --watch 2` làm mới terminal mỗi hai giây. Có thể kèm `--json`. HTML là ảnh chụp trạng thái tại thời điểm xuất. Sổ ghi thời gian chờ, kết quả và dữ liệu token, chi phí khi có. Giá trị trống nghĩa là thiếu dữ liệu. Vòng lặp công cụ được kiểm tra trên sự kiện đã thu về, không ngắt luồng đang chạy giữa chừng.
- `CREW_ADAPTIVE=1` bật [xếp thứ tự model](../company/lib/scheduling.py) cho chuỗi `fast` và `code` theo tỷ lệ thành công và thời gian trong 24 giờ. Cần ít nhất ba mẫu cho mỗi model để dùng điểm đo. Các giới hạn engine, quota và vai trò vẫn áp dụng.

### Đối soát sau sự cố

1. Dùng `crew dashboard --run ID --json` và `crew needs-you`. Kiểm tra phiên bản tệp, lịch sử thao tác bên ngoài, tiến trình còn sống và bằng chứng. Với kế hoạch bị ngắt, dùng `plan resume` để nhận diện tiến trình đã kết thúc. Giữ nguyên các việc chưa thể kết luận.
2. Đọc và xử lý các yêu cầu chờ theo đúng thẩm quyền. Giữ nguyên giới hạn quyền nếu thao tác bị từ chối. Không đổi engine để lách quyền.
3. Nếu có thể thử lại an toàn, dùng `crew reconcile ID TASK TOKEN retry` với mã lượt hiện tại từ dashboard. Sau đó mở lại kế hoạch hoặc giao lại việc. Dùng `abort` khi cần dừng. Với việc riêng lẻ, `accept` đóng lượt đã được xác nhận thủ công. Kế hoạch không cho dùng `accept` để bỏ qua tiêu chí.
4. Với tác động bên ngoài, cần kiểm tra hệ thống đích. SQLite chỉ điều phối các tiến trình dùng chung sổ và đúng mã run, task. Hệ thống không thể đảm bảo ghi đúng một lần ở mọi dịch vụ ngoài.

### Phê duyệt, nghiên cứu và bộ nhớ

- **Postiz.** Khi tải tệp, tạo hoặc sửa bài, gọi công cụ không kèm mã để lấy `approval_payload`. Lưu riêng đối tượng này thành tệp cục bộ có quyền truy cập hạn chế. Sáu trường là `action`, `channel`, `account`, `target`, `version`, `content`. Điều phối viên có quyền dùng `crew approval request FILE --ttl 1800` rồi `crew approval review FILE --gate GATE`. Chỉ người có quyền quyết định mới xác nhận đúng thao tác qua `crew gate resolve GATE approved`. Gọi lại công cụ với `approval_gate=GATE`. Công cụ tự dùng mã trước khi ghi. **Không chạy `approval consume` riêng trước khi gọi Postiz.** Nếu mất phản hồi, kiểm tra hệ thống đích trước khi xin mã mới. Không dùng lại quyết định đã hết hạn, đã dùng hay sai nội dung.
- Hồ sơ MORETECH chặn `approval`, `reconcile`, `plan`, `isolate`, `research` và tự duyệt. Giữ nguyên thẩm quyền chủ shop. Mỗi dịch vụ ngoài cần kiểm tra riêng tại điểm thực thi.
- **Nghiên cứu công khai.** `crew research --discover --question "Câu hỏi thứ nhất? Câu hỏi thứ hai?" --run demo-research` gọi worker đọc theo từng câu, có thể dùng quota. Không gửi thông tin nội bộ. Hai địa chỉ khác trang chỉ là đầu mối. Khi biết đơn vị phát hành, khai báo cùng giá trị `publisher` cho mọi tài liệu của họ. Nếu thiếu trường này, Jarvis suy ra từ tên miền và có thể đếm thừa nguồn độc lập. Dùng `crew research claims.json --question "Câu hỏi thứ nhất?"` để so trích dẫn với tệp nguồn cục bộ. Đọc lại vị trí, nhà phát hành và ý nghĩa câu trích. `fact_checked=false` kể cả khi đủ trích dẫn. Ví dụ cấu trúc đầu vào với một nguồn như sau.

```json
[{"claim":"TestResult lưu lý do bỏ qua","sources":[{"url":"https://github.com/python/cpython/blob/v3.12.13/Lib/unittest/result.py","file":"result.py","quote":"self.skipped.append((test, reason))","publisher":"Python","stance":"support"}]}]
```

- **Bộ nhớ.** `crew memory show --scope repo --query "worker timeout" --max-chars 8000 --json` cho biết dòng được chọn và lý do. Xếp hạng theo từ khóa, nhãn `[priority=0]` đến `[priority=5]`, `[confidence=0]` đến `[confidence=5]`, ngày và vị trí. Bật `CREW_CONTEXT=1` khi muốn nạp đoạn bộ nhớ cục bộ theo nhiệm vụ kỹ thuật. Tính năng này tắt mặc định và không áp dụng cho researcher hoặc hồ sơ MORETECH. Xem [quy trình bộ nhớ](jarvis-memory.md).
- **Tệp bên ngoài.** Xem trước bằng `crew isolate --image php:cli --file sample.php --dry-run -- php sample.php`. Kiểm tra ảnh cục bộ và tệp trước khi chạy. Không đưa thông tin xác thực vào tệp hoặc tham số.

## Kiểm chứng và chạy lại

Đạt **351 test chính** với Python 3.12.13. Lần kiểm tra cuối chạy riêng **16 test trong thư mục bench** bằng pytest 9.2.0 trên Python 3.13 và đều đạt. Các phép đo so sánh ở bảng dùng Python 3.12.13. Đã kiểm biên dịch các tệp Python thay đổi và chạy `git diff --check`. Ruff còn 123 cảnh báo ở tập tệp so sánh, bằng bản trước. Không có cảnh báo mới khi đối chiếu theo tệp, mã và thông báo.

```sh
python3.12 -B -m unittest discover -s company
pytest -p no:cacheprovider -q bench
python3.12 -B bench/safety_bench.py --root "$BEFORE"
python3.12 -B bench/safety_bench.py --root .
python3.12 -B bench/dispatch_bench.py --root "$BEFORE" --rounds 5
python3.12 -B bench/dispatch_bench.py --root . --rounds 5
python3.12 -B bench/recovery_bench.py
```

`BEFORE` trỏ tới bản sao trước khi sửa. Đặt Python 3.12 ở đầu PATH để tiến trình con dùng cùng phiên bản. Lặp cặp lệnh đo điều phối ba lần để thu đủ 225 thời gian mỗi bên. Các lệnh trong khối này dùng dữ liệu thử cục bộ. Các ví dụ Codex thật ở trên được chạy riêng.
