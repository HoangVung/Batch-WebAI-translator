---
name: hieu-dinh-ban-dich
description: Hiệu đính bản dịch sách đã có ảnh hoặc PDF tiếng Việt. Dùng để đối chiếu nguyên bản với bản Việt ở chỗ chuyển trang, sửa trực tiếp đoạn nối trên bản sao ảnh và xuất PDF hiệu đính có thể kiểm lại. Không dùng để chạy lô dịch mới hay sửa toàn văn khi chỉ được giao rà đoạn nối.
---

# Hiệu đính đoạn nối trang

Mục tiêu là đọc hai trang liên tiếp như một đoạn liền, giữ đúng phần ý nằm ở mỗi trang gốc. Bản tiếng Việt đang có là bản để soát và làm nền sửa; nguyên bản là căn cứ. Không dùng dịch ngược hoặc kết quả OCR làm bằng chứng duy nhất.

## 1. Chốt đầu vào và phạm vi

- Cần đúng ấn bản PDF/ảnh gốc, thư mục ảnh Việt hoặc PDF Việt tương ứng, nơi lưu riêng bản hiệu đính và phạm vi được giao. So bìa, ISBN nếu có, số trang và vài trang mốc (đầu chương, hình/công thức, cuối sách); đúng tổng số file không chứng minh đúng cuốn. Nếu thiếu căn cứ, không sửa bằng suy đoán.
- Lập bảng ánh xạ số trang PDF → số in → tên ảnh gốc → tên ảnh Việt. Kiểm lỗ/trùng chỉ số, ảnh không giải mã được, và nội dung sai/lặp bằng mắt ở cặp đang rà. Giữ bìa, trang trắng và trang đặc biệt theo nguồn. Chỉ loại trang metadata hoặc trang trùng khi có bằng chứng và phạm vi cho phép; ghi lý do.
- Chọn thư mục làm việc ngoài data gốc, có nhật ký và thư mục bản sao. Không ghi đè ảnh Việt đang có, PDF đã giao hay ảnh gốc; không sửa log/checkpoint của app. Không khởi chạy app, gửi tài liệu sang dịch vụ khác, hoặc đổi quyền chia sẻ chỉ vì skill này được gọi.

## 2. Rà từng cặp trang

1. Xem bằng mắt bốn vùng: cuối trang n và đầu n+1 của **cả nguồn lẫn bản Việt**. Khi là trang nhiều cột, theo thứ tự đọc thật; xem cả hình, chú thích và công thức liên quan. Mở rộng thêm trang hoặc đoạn khi còn mơ hồ; loại tiêu đề chạy và số trang khỏi câu đang nối.
2. Viết câu/đẳng thức hoàn chỉnh theo nguồn; chọn điểm cắt tiếng Việt và ghi riêng chính xác đuôi trang n / đầu trang n+1. Giữ điều kiện, ký hiệu, tham chiếu và dấu câu; không lặp chủ ngữ/vế câu, không tự chèn dấu lửng hay đổi đầu câu thành tiêu đề. Nếu nguồn có dấu lửng chủ ý thì giữ. Chuyển mục, bìa hoặc trang trắng hợp lệ thường không cần nối.
3. Quyết định một trong bốn trạng thái: **giữ nguyên / sửa cục bộ / dựng lại ngoại lệ / chờ đối chiếu**. Nếu thấy sai ngoài chỗ nối, ghi riêng; không âm thầm mở rộng thành hiệu đính toàn văn. Nếu bản Việt chứa ảnh sai sách, sai trang hoặc không thể phục hồi cục bộ, xác minh từ ảnh gốc và các trang kề; dựng lại riêng trang đó khi phạm vi cho phép và ghi rõ ngoại lệ. Không dựng lại cả trang chỉ vì một dấu câu.
4. Nếu tiếp tục lượt trước, dùng **bản sao mới nhất** làm nền. Xem lại cả hai đầu của trang đã sửa vì hai cặp kề nhau có thể cùng chạm một ảnh.

Ví dụ quyết định: nguồn nối “sáng tạo, khám phá hoặc / phát minh, ...”; bản Việt đang ghi “hoặc…” / “Trong việc phát minh, ...”. Sửa thành “hoặc” / “phát minh, ...”, không kéo cả đoạn sang trang kế tiếp.

## 3. Sửa và kiểm bản sao

- Sao đúng ảnh chuẩn đã xác minh. Chỉ thay vùng chữ cần sửa, giữ hình/lưới, công thức, số trang, khổ pixel và tỷ lệ. Dùng phông có dấu tiếng Việt và ký hiệu toán; giữ DPI nếu ảnh gốc đã khai báo. Không dùng JPEG để lưu ảnh vá vì có thể làm đổi pixel ngoài vùng; ưu tiên PNG không mất dữ liệu. Không phóng ảnh chỉ để báo tăng độ nét.
- Lưu tọa độ vùng sửa (gốc tọa độ góc trên trái, `x0 y0 x1 y1`, cận phải/dưới không bao gồm). So từng pixel ngoài hợp các vùng. Có thể dùng trình kiểm [verify_patch.py](scripts/verify_patch.py) với Python + Pillow, hoặc công cụ có kết quả tương đương:

  ```text
  python .agents/skills/hieu-dinh-ban-dich/scripts/verify_patch.py anh-nen.png anh-sua.png --rect 100 840 960 890 --rect 95 910 960 955
  ```

  Với trang đã có nhiều lần sửa, kiểm bước mới so với bản sao trước bước đó; trước khi xuất, so với bản ban đầu bằng toàn bộ vùng đã ghi của trang. Trang dựng lại toàn bộ là ngoại lệ: không tuyên bố bảo toàn pixel; xem lại toàn trang và cả hai điểm nối.
- Mở ảnh trước/sau và đọc lại nguyên câu ở kích thước thật. Kiểm dấu tiếng Việt, ký hiệu, độ rõ, chồng chữ/cắt dòng và những điểm nối đã sửa trước đó. Không có công cụ đọc ảnh trực tiếp thì ghi “chưa kiểm trực quan”, không xác nhận hoàn tất.

## 4. Nhật ký, xuất và bàn giao

- Mỗi cặp ghi: `số PDF/số in | tên ảnh | trạng thái | căn cứ nguồn | câu hoàn chỉnh và điểm cắt | file sao + vùng sửa | kết quả kiểm`. Khi dừng, ghi cặp tiếp theo, số đã rà trên tổng và các lỗi ngoài phạm vi; để AI khác tiếp tục mà không rà trùng.
- Chỉ xuất bản hoàn chỉnh khi đủ phạm vi đã chốt và giải quyết các cặp còn chờ. Ghép đúng thứ tự: ảnh/trang bản sao thay đúng vị trí; trang không sửa lấy từ bản Việt đang có, không kết xuất lại hoặc nén lại nếu có thể sao nguyên trang. Giữ khung trang vật lý của PDF đã giao trừ khi người dùng yêu cầu chuẩn hóa khổ. Nếu chỉ có bộ ảnh, xác minh khổ xuất từ nguồn trước.
- Lưu PDF riêng có hậu tố `- Hiệu đính đoạn nối.pdf` cạnh bản Việt nếu được phép. Mở lại để kiểm tổng và thứ tự trang, bìa/cuối, vài trang có công thức và các trang thay; so trang không sửa, mã kiểm tra file đích khi lưu qua ổ đồng bộ. Bàn giao link, số cặp đã rà, số chỗ sửa và ngoại lệ. Nêu rõ đây là bản hiệu đính đoạn nối, không phải cam kết đã soát toàn văn.
