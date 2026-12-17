"""Gemini Web operations for the shared batch worker."""
import os
import re
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import Error, TimeoutError
from blank_source import TRANSCRIPTION_PROMPT
from worker_control import STOP_FILE_ENV, check_stop_requested, cooperative_sleep as sleep, wait_for_continue

URL = "https://gemini.google.com/app"
CONFIRM_SECONDS = 45
IMAGE_PROMPT = ("Hãy tạo một hình ảnh mới từ ảnh gốc đã tải lên. Thay chữ trong ảnh bằng bản dịch "
                "tiếng Việt ở trên, giữ nguyên bố cục, màu sắc và hình minh họa. Trả về hình ảnh.")
PROMPT_INPUT = '[data-test-id="prompt-input"][contenteditable=true]:visible'
EDITOR = f'rich-textarea [contenteditable=true]:visible, .ql-editor[contenteditable=true]:visible, {PROMPT_INPUT}'
TURN = 'model-response:visible, section[data-test-id="model-response"]:visible'
QUERY = 'user-query:visible, section[data-test-id="user-query"]:visible'
BUSY = ('button[aria-label*="Stop response" i]:visible, button[aria-label*="Stop generating" i]:visible, '
        'button[aria-label*="Dừng" i]:visible, button.stop:visible, model-response [aria-busy=true]:visible')
DOWNLOAD = re.compile(
    r"^\s*(?:download (?:the )?(?:full[- ](?:size|resolution)(?: image)?|original image)"
    r"|tải ảnh có kích thước đầy đủ xuống"
    r"|tải(?: xuống| về)? (?:(?:(?:hình )?ảnh )?(?:(?:ở|có|với) )?kích thước đầy đủ"
    r"|(?:hình )?ảnh gốc)|tải kích thước gốc)\s*$", re.I)
IMAGE_MENU = re.compile(r"^\s*(?:image options|more (?:image options|options for (?:this |the )?image)"
                        r"|tùy chọn (?:cho )?(?:hình )?ảnh|tùy chọn khác cho (?:hình )?ảnh)\s*$", re.I)
MORE = re.compile(r"^\s*(?:more(?: options)?|thêm(?: tùy chọn)?|(?:tùy|lựa) chọn khác)\s*$", re.I)
IMAGE_EDIT = re.compile(r"^\s*(?:Edit(?: image)?|Chỉnh sửa(?: (?:hình )?ảnh)?)\s*$", re.I)
IMAGE_COPY = re.compile(r"^\s*(?:Copy(?: image)?|Sao chép(?: ảnh)?)\s*$", re.I)
IMAGE_SHARE = re.compile(r"^\s*(?:Share(?: image)?|Chia sẻ(?: ảnh)?)\s*$", re.I)
IMAGE_ANIMATE = re.compile(r"^\s*(?:Animate(?: image)?|Create (?:an? )?(?:animation|GIF)|Tạo ảnh động)\s*$", re.I)
MENU_DOWNLOAD = re.compile(r"^\s*(?:Download(?: image)?|Tải xuống(?: ảnh)?|Tải ảnh xuống)\s*$", re.I)
ELLIPSIS_NAMES = re.compile(r"^\s*(?:\.{3}|…|⋯|more_horiz|more_vert)\s*$", re.I)

IMAGE_CONTAINER = (
    "xpath=ancestor::*[self::generated-image or self::image-generation-output "
    "or @data-test-id='generated-image' or @data-testid='generated-image'][1]"
)
DOWNLOAD_TARGET_TIMEOUT = 2500
DOWNLOAD_CLICK_TIMEOUT = 5000
DOWNLOAD_EVENT_TIMEOUT = 30000

LIMIT = re.compile(r"(?:reached|hit|exceeded|run out of).{0,65}(?:limit|quota|generations)|"
                   r"(?:đạt|vượt|hết).{0,50}(?:giới hạn|hạn mức|lượt)|try again (?:tomorrow|after|in \d)|"
                   r"thử lại (?:vào|sau \d)|too many requests", re.I)
REFUSAL = re.compile(r"^(?:I (?:can't|cannot|can’t|am unable to)|I'm unable to|Tôi không thể|Mình không thể|"
                     r"Yêu cầu của bạn nằm ngoài khả năng|Sorry, I can|Rất tiếc, (?:tôi|mình) không thể)", re.I)


class Paused(RuntimeError):
    """Keep the image pending and prevent automatic resubmission."""


class PreSendTabCrash(Paused):
    """A renderer crash reported by new_chat, before upload or prompt submission."""

    def __init__(self, reason, chat_url):
        self.chat_url = chat_url
        super().__init__(reason)


class QuotaExhausted(Paused):
    def __init__(self, stage, evidence):
        self.evidence = evidence
        self.detected_at = time.time()
        self.quota_kind = "gemini"
        super().__init__(f"{stage} • Gemini đã hết lượt")


# A retry timer, temporary throttling or an almost-full warning alone is ambiguous.
EXHAUSTED = re.compile(
    r"\b(?:you(?:['’]ve| have)?|bạn(?: hiện)?(?: đã)?)\s+(?:reached|hit|exceeded|run out of|"
    r"đạt(?: đến)?|vượt(?: quá)?|dùng hết|sử dụng hết|hết)\s+[^.!?\n]{0,65}?"
    r"(?:limit\b|quota\b|generations\b|giới hạn|hạn mức|lượt)|"
    r"\b(?:đã (?:đạt(?: đến)?|vượt(?: quá)?|hết|dùng hết|sử dụng hết)|không còn) "
    r"(?:giới hạn|hạn mức|lượt)|\b(?:limit|quota) (?:has been )?(?:reached|exceeded|exhausted)\b|"
    r"\b(?:giới hạn|hạn mức)[^.!?\n]{0,45} đã (?:hết|đạt|bị vượt)|"
    r"\b(?:you(?:['’]ve| have) used (?:up )?all|you have no more) [^.!?\n]{0,45}(?:generations|requests|images|prompts)", re.I)
USAGE_SECTION = re.compile(r"mức sử dụng hiện tại|hạn mức h[ằà]ng tuần|current usage|weekly limit", re.I)
FULL = re.compile(r"(?:đã sử dụng|used)\s*100\s*%|(?<![\d.,])100\s*%\s*used", re.I)


def exhaustion_notice(text):
    if re.search(r"\b(?:almost|nearly|sắp|gần)\b|(?<!\d)\d{1,2}\s*%", text, re.I):
        return False
    return bool(EXHAUSTED.search(text))


def usage_evidence(text):
    """Keep each percentage and its reset time within its own usage section."""
    sections = list(USAGE_SECTION.finditer(text))
    for index in reversed(range(len(sections))):
        start = sections[index].start()
        end = sections[index + 1].start() if index + 1 < len(sections) else len(text)
        block = " ".join(text[start:end].split())[:200]
        if FULL.search(block):
            return block
    return None


def check_usage(page, stage):
    """Read the signed-in profile in a separate tab, preserving any pending turn."""
    current = urlparse(page.url)
    if current.netloc != "gemini.google.com":
        return
    prefix = re.match(r"^/u/\d+/", current.path)
    usage = None
    try:
        usage = page.context.new_page()
        usage.goto("https://gemini.google.com" + (prefix.group() if prefix else "/") + "usage",
                   wait_until="domcontentloaded", timeout=12000)
        usage.get_by_text(re.compile(r"\d+\s*%")).first.wait_for(timeout=5000)
        dest = urlparse(usage.url)
        if dest.scheme == "https" and dest.netloc == current.netloc and re.fullmatch(r"/(?:u/\d+/)?usage/?", dest.path):
            evidence = usage_evidence(usage.locator("body").inner_text(timeout=2000))
            if evidence:
                raise QuotaExhausted(stage, evidence)
    except Error:
        print("Gemini • chưa đọc được trang hạn mức, theo dõi thông báo trong chat")
    finally:
        if usage is not None:
            try:
                usage.close()
            except Error:
                pass


def has_signin_control(page):
    # "Get started" / "Bắt đầu" can be an onboarding CTA in a signed-in
    # composer. Only block on a genuine sign-in control or Google auth link.
    label = re.compile(r"^(?:sign in|log in|đăng nhập)$", re.I)
    role_signin = page.get_by_role("link", name=label).or_(
        page.get_by_role("button", name=label)).filter(visible=True)
    return bool(role_signin.count() or page.locator(
        '.sign-in-button:visible, '
        'a[href^="https://accounts.google.com/ServiceLogin" i]:visible, '
        'a[href^="https://accounts.google.com/signin" i]:visible, '
        'a[href^="https://accounts.google.com/v3/signin" i]:visible'
    ).count())


def guard(page, stage, *, allow_usage=False):
    check_stop_requested()
    url = urlparse(page.url)
    if url.hostname != "gemini.google.com" or has_signin_control(page):
        raise Paused(f"{stage} • cần đăng nhập lại Google")
    alerts = " ".join(page.locator('[role=alert]:visible, [role=status]:visible, '
                                   'mat-snack-bar-container:visible, [role=dialog]:visible').all_inner_texts())
    if re.search(r"unusual (?:traffic|activity)|lưu lượng truy cập bất thường|verify you are human|xác minh bạn là người", alerts, re.I):
        raise Paused(f"{stage} • Google yêu cầu xác minh")
    if exhaustion_notice(alerts):
        raise QuotaExhausted(stage, alerts[:500])
    if LIMIT.search(alerts) and not re.search(r"\b(?:almost|nearly|sắp|gần)\b|(?<!\d)\d{1,2}\s*%", alerts, re.I):
        raise Paused(f"{stage} • Gemini yêu cầu chờ, chưa xác nhận hết hạn mức")
    # Playwright may deliver a navigation event during any of the checks above.
    url = urlparse(page.url)
    if url.scheme != "https" or url.netloc != "gemini.google.com":
        raise Paused(f"{stage} • cần đăng nhập lại Google")
    if re.fullmatch(r"/(?:u/\d+/)?usage/?", url.path):
        evidence = usage_evidence(page.locator("body").inner_text(timeout=2000))
        if evidence:
            raise QuotaExhausted(stage, evidence)
        if allow_usage:
            return url
    if not re.match(r"^/(?:u/\d+/)?app(?:/|$)", url.path):
        raise Paused(f"{stage} • trang hiện tại không còn là cuộc trò chuyện Gemini")
    return url


def browser_error(exc):
    detail = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
    return detail[:240]


def empty_chat(page, *, recover_draft=False):
    url = urlparse(page.url)
    if url.hostname != "gemini.google.com" or not re.fullmatch(r"/(?:u/\d+/)?app/?", url.path):
        return False
    editor = page.locator(EDITOR)
    if editor.count() != 1 or page.locator(f"{TURN}, {QUERY}, {BUSY}").count():
        return False
    draft = editor.inner_text(timeout=3000).strip()
    if not draft:
        return not attachment_count(page)
    # Gemini can restore the previous upload's unsent prompt even on /app.
    if (recover_draft and draft == TRANSCRIPTION_PROMPT and not attachment_count(page)
            and not page.locator('[role=dialog]:visible, file-preview:visible, '
                                 'uploader-file-preview:visible, .attachment-container:visible').count()):
        guard(page, "Mở chat")
        editor.fill("", timeout=3000)
        print("Gemini • Mở chat • đã dọn nháp lệnh chép không kèm tệp")
        sleep(.5)
        return empty_chat(page)
    return False


def new_chat_control(page):
    name = re.compile(r"new chat|trò chuyện mới", re.I)
    return page.get_by_role("link", name=name).or_(page.get_by_role("button", name=name)).filter(visible=True)


def new_chat(page, timeout=60):
    account = re.match(r"^/u/\d+/", urlparse(page.url).path)
    target = f"https://gemini.google.com{account.group()}app" if account else URL
    # Retry only before attaching a file or submitting any prompt.
    for attempt in range(2):
        check_stop_requested()
        stage = "Mở chat"
        try:
            use_control = False
            if attempt or not empty_chat(page):
                if not attempt and urlparse(page.url).hostname == "gemini.google.com":
                    control = new_chat_control(page)
                    if control.count():
                        guard(page, stage)
                        control.first.click(timeout=3000)
                        use_control = True
                if not use_control:
                    page.goto(target, wait_until="domcontentloaded", timeout=timeout * 1000)
            wait_empty_chat(page, min(timeout, 10) if use_control else timeout, clicked=use_control)
            # Keep the model already selected in Gemini. The composer may have no model menu.
            guard(page, stage)
            if not empty_chat(page):
                raise Paused("Mở chat • cuộc trò chuyện không còn trống")
            return
        except Error as exc:
            detail = browser_error(exc)
            reason = f"{stage} • {detail}"
            if re.fullmatch(r"(?:[\w.]+: )?(?:Target|Page) crashed\.?", detail, re.I):
                # Navigating within a crashed renderer does not replace it.
                raise PreSendTabCrash(reason, target) from exc
            if attempt or page.is_closed():
                raise Paused(reason) from exc
            print(f"Gemini • {reason} • thử mở lại chat một lần")


def wait_empty_chat(page, timeout, *, clicked=False):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        guard(page, "Mở chat")
        if empty_chat(page):
            return
        if not clicked and page.locator(EDITOR).count() == 1:
            control = new_chat_control(page)
            if control.count():
                control.first.click(timeout=3000)
                clicked = True
        sleep(.5)
    if empty_chat(page, recover_draft=True):
        return
    print(f"Gemini • Mở chat • ô nhập={page.locator(EDITOR).count()}, "
          f"lượt={page.locator(f'{TURN}, {QUERY}').count()}, bận={page.locator(BUSY).count()}, "
          f"ảnh={attachment_count(page)}, hộp thoại={page.locator('[role=dialog]:visible').count()}")
    raise Error("chưa xác nhận được cuộc trò chuyện trống")


def prepare_image(page, source):
    """Recover a Usage redirect only before the first prompt is sent."""
    initial = urlparse(page.url)
    account = re.match(r"^/u/\d+/", initial.path)
    target = f"https://gemini.google.com{account.group()}app" if account else URL
    for attempt in range(2):
        try:
            new_chat(page)
            upload(page, source)
            wait_attached(page)
            guard(page, "Tải lên")
            return
        except QuotaExhausted:
            raise
        except (Paused, Error) as exc:
            current = urlparse(page.url)
            if (current.scheme != "https" or current.netloc != "gemini.google.com"
                    or not re.fullmatch(r"/(?:u/\d+/)?usage/?", current.path)):
                raise
            check_stop_requested()
            if attempt:
                raise Paused("Tải lên • Gemini tiếp tục chuyển sang trang hạn mức") from exc
            print("Gemini • chuyển sang trang hạn mức trước khi gửi • mở lại chat và tải lại ảnh một lần")
            page.goto(target, wait_until="domcontentloaded", timeout=60000)
            wait_empty_chat(page, 30, clicked=True)


def upload(page, source):
    guard(page, "Tải lên")
    if page.locator(PROMPT_INPUT).count() == 1:
        picker = page.locator('main input[type=file][multiple]:not([capture]):not([webkitdirectory])')
        if picker.count() == 1:
            picker.set_input_files(str(source), timeout=5000)
            return
    picker = page.locator('input[type=file][accept*="image" i], input[type=file]:not([accept])')
    if picker.count() == 1:
        picker.set_input_files(str(source), timeout=5000)
        return
    page.get_by_role("button", name=re.compile(
        r"uploads|add files|upload files|nội dung tải lên|thêm tệp|thêm tệp và công cụ", re.I
    )).first.click(timeout=5000)
    more = page.get_by_role("button", name=re.compile("other upload options|lựa chọn tải lên khác", re.I))
    if more.count():
        more.first.click(timeout=3000)
    item = page.get_by_text(re.compile(r"^(upload files?|tải tệp lên|tải tệp từ máy tính)$", re.I))
    with page.expect_file_chooser(timeout=8000) as chooser:
        item.first.click(timeout=5000)
    chooser.value.set_files(str(source))


def attachments(page):
    return page.locator('input-area-v2 img:visible, .input-area-container img:visible, '
                        'file-preview img:visible, .attachment-container img:visible, '
                        'uploader-file-preview img:visible').filter(visible=True)


def attachment_count(page):
    if page.locator(PROMPT_INPUT).count() == 1:
        # Count files, not thumbnails (an attachment can render multiple images).
        return page.get_by_role("list", name=re.compile(r"^(Tệp đính kèm|Attachments)$", re.I)
                                ).get_by_role("listitem").filter(visible=True).count()
    return attachments(page).evaluate_all("""imgs => imgs.filter(i =>
        !i.closest('user-query,model-response,aside,nav,button') &&
        i.complete && i.naturalWidth && i.width >= 40 && i.height >= 40 &&
        !/avatar|emoji|data:image\\/svg/i.test(i.src.slice(0,100))).length""")


def wait_attached(page, timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        guard(page, "Tải lên")
        count = attachment_count(page)
        if count > 1:
            raise Paused("Tải lên • phát hiện nhiều ảnh đính kèm")
        if count == 1 and not page.locator('input-area-v2 [role=progressbar]:visible, '
                                           '.input-area-container [role=progressbar]:visible').count():
            return True
        sleep(.5)
    raise Paused("Tải lên • chưa xác nhận được ảnh đính kèm")


def candidates(turn):
    return turn.locator("img:visible").evaluate_all("""imgs => imgs.filter(i =>
        !i.closest('user-query,aside,nav,.preview-image-button') && i.complete &&
        i.naturalWidth >= 80 && i.naturalHeight >= 80 && i.width >= 80 && i.height >= 80 &&
        !/avatar|emoji|data:image\\/svg/i.test(i.src.slice(0,100))
    ).map(i => i.currentSrc || i.src)""")


def latest_responses(page):
    """Gemini can render several response blocks for a single user query."""
    query = page.locator(QUERY).last
    container = query.locator("xpath=ancestor::div[contains(concat(' ',normalize-space(@class),' '),"
                              "' conversation-container ')][1]")
    if container.count():
        return container.locator(TURN)
    # Flat chat markup: only include responses following the last query.
    return query.locator("xpath=following-sibling::*[self::model-response or "
                         "(self::section and @data-test-id='model-response')]").filter(visible=True)


def wait_for_missing_turn(page, stage, prompt, counts):
    """Leave the original tab open. Continue only observes the existing turn."""
    editor = page.locator(EDITOR)
    draft = "không thấy ô nhập"
    if editor.count() == 1:
        content = editor.inner_text(timeout=2000).strip()
        draft = "còn nguyên lệnh" if content == prompt else ("trống" if not content else "đã thay đổi")
    print(f"Gemini • {stage} • {counts} • ô nhập: {draft} • số tệp: {attachment_count(page)}")
    if not os.environ.get(STOP_FILE_ENV):
        raise Paused(f"{stage} • {counts}, đã dừng để tránh gửi trùng")
    check_usage(page, stage)
    try:
        page.bring_to_front()
    except Error:
        pass
    print("\nMANUAL_ACTION_REQUIRED")
    print(f"Gemini • {stage} • đang giữ cửa sổ để kiểm tra. Không gửi lại nếu lệnh đã xuất hiện.")
    print("Khi thấy đúng lệnh trong chat này, bấm Tiếp tục để kiểm tra lại. Bấm Dừng để kết thúc lô.", flush=True)
    try:
        wait_for_continue("Chờ kiểm tra Gemini... ")
    except EOFError as exc:
        raise Paused(f"{stage} • mất kết nối với ứng dụng") from exc


SEND_NAME = re.compile(
    r"^\s*(?:send(?: (?:message|prompt))?|gửi(?: (?:tin nhắn|câu lệnh|lời nhắc|yêu cầu))?)\s*$",
    re.I,
)
SEND_READY_SECONDS = 15
SEND_TRIAL_TIMEOUT = 3500


def _send_button(page, editor):
    composer = editor.locator(
        "xpath=ancestor::*[self::input-area-v2 or contains(concat(' ',normalize-space(@class),' '),"
        "' input-area-container ')][1]"
    )
    scope = composer if composer.count() == 1 else page
    return scope.get_by_role("button", name=SEND_NAME).or_(
        scope.locator("button.send-button, button[data-test-id='send-button']")
    ).filter(visible=True)


def _can_press_translation_enter(page, editor, chat, prompt, users, turns, u, n):
    # An alternate gesture is only allowed before any actual send attempt.
    if (urlparse(page.url) != chat or users.count() != u or turns.count() != n
            or page.locator(BUSY).count() or page.get_by_role("dialog").filter(visible=True).count()
            or editor.count() != 1 or not editor.is_editable()
            or editor.inner_text(timeout=2000).strip() != prompt or attachment_count(page)):
        return False
    return editor.evaluate("(el) => el === document.activeElement || el.contains(document.activeElement)")



def submit(page, prompt, stage, *, image=False, attached=False, timeout=900, stable=4):
    """Submit once. Only a new user turn followed by its model turn can complete it."""
    guard(page, stage)
    users, turns = page.locator(QUERY), page.locator(TURN)
    u, n = users.count(), turns.count()
    if u != n or page.locator(BUSY).count():
        raise Paused(f"{stage} • lượt trước chưa kết thúc")
    old = set(page.locator('img').evaluate_all('imgs => imgs.map(i => i.currentSrc || i.src)')) if image else set()
    editor = page.locator(EDITOR)
    editor.fill(prompt, timeout=8000)
    if editor.inner_text().strip() != prompt or (attached and attachment_count(page) != 1):
        raise Paused(f"{stage} • chưa xác nhận được nội dung gửi")
    chat = urlparse(page.url)
    can_restore = re.fullmatch(r"/(?:u/\d+/)?app/[\w-]+/?", chat.path)
    can_try_enter = stage == "Dịch" and not image and not attached and u == n and u > 0 and bool(can_restore)
    send = _send_button(page, editor)
    ready = time.monotonic() + SEND_READY_SECONDS
    button_ready = False
    while time.monotonic() < ready:
        guard(page, stage)
        if send.count() == 1 and send.is_enabled() and send.get_attribute("aria-disabled") != "true":
            button_ready = True
            break
        sleep(.25)

    if button_ready and can_try_enter:
        try:
            # Playwright trial runs actionability checks without dispatching a click.
            send.click(trial=True, timeout=SEND_TRIAL_TIMEOUT)
        except TimeoutError:
            button_ready = False
            print(f"Gemini • {stage} • nút gửi không bấm được trước khi gửi")
    used_enter = False
    if not button_ready:
        guard(page, stage)
        if not (can_try_enter and _can_press_translation_enter(
                page, editor, chat, prompt, users, turns, u, n)):
            raise Paused(f"{stage} • nút gửi chưa sẵn sàng; không gửi lại")
        used_enter = True
        print(f"Gemini • {stage} • thử Enter một lần trên lệnh còn nguyên trong ô nhập")
    try:
        if used_enter:
            editor.press("Enter", timeout=5000)
        else:
            # Never switch to Enter if this real click times out after possible dispatch.
            send.click(timeout=5000)
    except Error as exc:
        print(f"Gemini • {stage} • chưa xác nhận được thao tác gửi ({type(exc).__name__})")
        # A timeout may happen after dispatch. Observe, never submit twice.
    start = time.monotonic()
    confirm_since = start
    restored = False
    last, since = None, start
    extra_since = None
    checked_usage = False
    while time.monotonic() - start < timeout:
        current = guard(page, stage, allow_usage=bool(can_restore))
        # The first send starts at /app. Gemini assigns its conversation ID
        # asynchronously, so the pre-click URL alone cannot recover this turn.
        if (not can_restore and u == n == 0 and re.fullmatch(r"/(?:u/\d+/)?app/?", chat.path)
                and re.fullmatch(re.escape(chat.path.rstrip("/")) + r"/[\w-]+/?", current.path)):
            chat = current
            can_restore = True
            confirm_since = time.monotonic()
        if can_restore and re.fullmatch(r"/(?:u/\d+/)?usage/?", current.path):
            check_stop_requested()
            if restored:
                raise Paused(f"{stage} • Gemini tiếp tục chuyển sang trang hạn mức")
            print("Gemini • quay lại chat từ trang hạn mức để kiểm tra lệnh đã gửi")
            page.goto(chat.geturl(), wait_until="domcontentloaded", timeout=30000)
            restored = True
            confirm_since = time.monotonic()
            last = extra_since = None
            continue
        if can_restore and current.path != chat.path:
            raise Paused(f"{stage} • không khôi phục được đúng cuộc trò chuyện")
        now = time.monotonic()
        user_count = users.count()
        if image and user_count > u + 1:
            # During rendering Gemini may briefly duplicate the query as well.
            extra_since = now if extra_since is None else extra_since
            last = None
            if now - extra_since < 3:
                sleep(.5)
                continue
        if user_count > u + 1 or (not image and turns.count() > n + 1):
            raise Paused(f"{stage} • có lượt ngoài dự kiến ({user_count} lệnh, {turns.count()} phản hồi)")
        extra_since = None
        queries = users.all_inner_texts()
        if can_restore and urlparse(page.url).path != current.path:
            continue
        if user_count != u + 1 or len(queries) != u + 1 or prompt not in queries[-1]:
            last = None
            if now - confirm_since > CONFIRM_SECONDS:
                if page.locator(BUSY).count():
                    sleep(.5)
                    continue
                if (can_restore and not restored and user_count == u and turns.count() == n
                        and not (used_enter and editor.count() == 1
                                 and editor.inner_text(timeout=2000).strip() == prompt)):
                    # If Enter left the draft intact, keep it available for manual intervention.
                    print(f"Gemini • {stage} • mở lại đúng chat để kiểm tra lệnh đã gửi")
                    page.goto(chat.geturl(), wait_until="domcontentloaded", timeout=30000)
                    restored = True
                    confirm_since = time.monotonic()
                    continue
                counts = f"chưa xác nhận được lệnh mới ({user_count}/{u + 1} lệnh, {turns.count()} phản hồi)"
                paused_at = time.monotonic()
                wait_for_missing_turn(page, stage, prompt, counts)
                confirm_since = time.monotonic()
                start += confirm_since - paused_at
                continue
        elif image or turns.count() == n + 1:
            turn = latest_responses(page) if image else turns.last
            # Thinking summaries can precede an empty answer for several seconds.
            text = re.split(r"(?im)^\s*(?:Gemini đã nói|Gemini said)\s*$",
                            "\n".join(turn.all_inner_texts()), maxsplit=1)[-1].strip()
            busy = bool(page.locator(BUSY).count())
            urls = list(dict.fromkeys(src for src in candidates(turn) if src not in old)) if image else []
            state = (text, urls)
            if busy or state != last:
                last, since = state, now
            elif now - since >= stable:
                if can_restore and urlparse(page.url).path != current.path:
                    continue
                if len(urls) > 1:
                    raise Paused(f"{stage} • có nhiều ảnh kết quả")
                if urls:
                    if page.locator(PROMPT_INPUT).count() == 1 and can_restore:
                        return _saved_image(page, chat.geturl(), prompt)
                    return urls[0]
                if len(text) <= 500 and EXHAUSTED.match(text) and exhaustion_notice(text):
                    raise QuotaExhausted(stage, text)
                if image and text and not checked_usage and now - since >= max(10, stable):
                    checked_usage = True
                    check_usage(page, stage)
                if LIMIT.search(text[:350]):
                    raise Paused(f"{stage} • Gemini yêu cầu chờ, chưa xác nhận hết hạn mức")
                if image and re.search(
                        r"(?:tôi|mình) chỉ có thể tạo (?:ra )?văn bản|I can only (?:generate|produce) text", text, re.I):
                    raise Paused(f"{stage} • Gemini chỉ trả văn bản")
                if REFUSAL.search(text):
                    raise Paused(f"{stage} • Gemini từ chối yêu cầu")
                if text and not image:
                    return text
        sleep(.5)
    raise Paused(f"{stage} • chưa xác nhận được kết quả, đã dừng để tránh gửi trùng")


def _saved_image(page, chat_url, prompt):
    """Read the same saved turn, allowing one refresh for delayed image storage."""
    def identity():
        users = page.locator(QUERY)
        if (page.url != chat_url or users.count() != 3 or page.locator(TURN).count() != 3
                or page.locator(BUSY).count() or prompt not in users.last.inner_text()):
            return None
        images = users.first.locator('img[alt]:not([alt=""])')
        if images.count() != 1:
            return None
        name = images.first.get_attribute("alt")
        if not name or not re.search(r"\.(?:jpe?g|png|webp)$", name, re.I):
            return None
        # Ignore hover controls and icon labels added on reload.
        texts = users.evaluate_all("""els => els.map(el => {
            const copy = el.cloneNode(true);
            copy.querySelectorAll('button,[role=button],[aria-hidden=true]').forEach(e => e.remove());
            return copy.textContent.trim();
        })""")
        return name, texts

    original = identity()
    if not original:
        raise Paused("Tải ảnh • chưa xác nhận được ảnh nguồn và ba lượt Gemini")
    check_stop_requested()
    page.goto(chat_url, wait_until="domcontentloaded", timeout=30000)
    deadline = time.monotonic() + 75
    refresh_at = deadline - 45
    previous = None
    while time.monotonic() < deadline:
        guard(page, "Tải ảnh")
        if page.url != chat_url:
            break
        if refresh_at and time.monotonic() >= refresh_at and not previous and not page.locator(BUSY).count():
            refresh_at = None
            page.goto(chat_url, wait_until="domcontentloaded", timeout=30000)
            continue
        urls = candidates(latest_responses(page)) if identity() == original else []
        if len(urls) == 1 and urls == previous:
            return urls[0]
        previous = urls
        sleep(1)
    raise Paused("Tải ảnh • không xác nhận được đúng ảnh trong chat đã lưu")


def _download_actions(scope, *, menu=False):
    roles = ("button", "link", "menuitem") if menu else ("button", "link")
    actions = scope.get_by_role(roles[0], name=DOWNLOAD)
    for role in roles[1:]:
        actions = actions.or_(scope.get_by_role(role, name=DOWNLOAD))
    # Icon-only toolbars sometimes provide a title rather than an accessible name.
    titled = scope.get_by_title(DOWNLOAD).and_(scope.locator(
        'button, a[href], [role="button"], [role="menuitem"], [role="link"]'))
    # aria-describedby is common for a tooltip rendered outside the toolbar.
    # Only a control in the current scope can claim that tooltip.
    described = scope.locator(
        'button[aria-describedby], a[href][aria-describedby], '
        '[role="button"][aria-describedby], [role="link"][aria-describedby], '
        '[role="menuitem"][aria-describedby]'
    ).filter(visible=True)
    tooltips = described.evaluate_all(
        """controls => controls.flatMap(control => control.getAttribute('aria-describedby')
            .split(/\\s+/).map(id => control.ownerDocument.getElementById(id))
            .filter(el => el && el.getAttribute('role') === 'tooltip')
            .map(el => [el.id, el.textContent.trim()]))"""
    )
    for tooltip_id, label in tooltips:
        if re.fullmatch(r"[A-Za-z0-9_.:-]+", tooltip_id) and DOWNLOAD.fullmatch(label):
            actions = actions.or_(described.and_(scope.locator(f'[aria-describedby~="{tooltip_id}"]')))
    return actions.or_(titled).filter(visible=True)


def _single_action(actions, description, *, wait=True):
    if wait and not actions.count():
        try:
            actions.first.wait_for(state="visible", timeout=DOWNLOAD_TARGET_TIMEOUT)
        except TimeoutError:
            return None
    count = actions.count()
    if count > 1:
        raise Paused(f"Tải ảnh • có nhiều {description}, không bấm nhầm")
    return actions if count == 1 else None


class DownloadControlMissing(Paused):
    """The full-size action has not been invoked."""


def _image_menu(opener, menus):
    if not menus.count():
        opener.click(timeout=DOWNLOAD_CLICK_TIMEOUT)
        menu = _single_action(menus, "menu đang mở")
        if menu is None:
            raise Paused("Tải ảnh • menu của ảnh không mở")
        return menu

    # On Continue the user may already have opened the image's Material menu.
    # Never toggle it closed or reuse a popup based on its labels alone.
    menu_id = opener.get_attribute("aria-controls") or ""
    if (menus.count() == 1 and opener.get_attribute("aria-expanded") == "true"
            and re.fullmatch(r"[A-Za-z0-9_.:-]+", menu_id)):
        owned = menus.and_(opener.page.locator(f'[id="{menu_id}"]'))
        if owned.count() == 1:
            return owned
    raise Paused("Tải ảnh • menu khác đang mở, không thể xác định lệnh tải")


def _full_size_action(page, turn, target):
    menus = page.get_by_role("menu").filter(visible=True)
    wrappers = target.locator(IMAGE_CONTAINER)

    def direct_actions():
        actions = _download_actions(turn)
        # Portaled toolbars are eligible only when the actual image or its
        # generated-image wrapper explicitly references that toolbar by ID.
        for owner in (target, wrappers):
            if owner.count() != 1:
                continue
            linked = " ".join(owner.get_attribute(attr) or "" for attr in ("aria-controls", "aria-owns"))
            for toolbar_id in set(linked.split()):
                if not re.fullmatch(r"[A-Za-z0-9_.:-]+", toolbar_id):
                    continue
                toolbar = page.get_by_role("toolbar").and_(page.locator(f'[id="{toolbar_id}"]'))
                if toolbar.count() == 1:
                    actions = actions.or_(_download_actions(toolbar))
        return actions

    # An open menu's backdrop blocks hover and can hide the image controls.
    if not menus.count():
        target.hover(timeout=4000)
        direct = _single_action(direct_actions(), "nút tải bản đầy đủ")
        if direct is None:
            # The hover can insert the toolbar or populate its tooltip asynchronously.
            direct = _single_action(direct_actions(), "nút tải bản đầy đủ", wait=False)
        if direct is not None:
            return direct

    # Clicking the image itself can launch Gemini's editing screen. Only use
    # an explicitly named image menu, or a menu within this image's own wrapper.
    opener = turn.get_by_role("button", name=IMAGE_MENU).or_(
        turn.locator('[data-test-id="image-overflow-menu-button"]'))
    if wrappers.count() == 1:
        opener = opener.or_(wrappers.get_by_role("button", name=MORE))
    opener = _single_action(opener.filter(visible=True), "menu của ảnh", wait=False)
    if opener is None:
        # Gemini's inline image overlay may be a plain div next to the image,
        # rather than a generated-image element. Require the sibling Edit
        # control and a unique menu trigger in the smallest such container.
        scopes = target.locator("xpath=ancestor::*[not(self::model-response) "
                                "and ancestor::model-response][position() <= 8]")
        for panel in reversed(scopes.all()):
            edit = panel.get_by_role("button", name=IMAGE_EDIT).filter(visible=True)
            if edit.count() != 1:
                continue
            candidate = panel.get_by_role("button", name=MORE).or_(
                panel.get_by_role("button", name=ELLIPSIS_NAMES)
            ).or_(panel.locator('button[aria-haspopup="menu"], [role="button"][aria-haspopup="menu"]'))
            candidate = candidate.and_(panel.locator('button:not(:has(img)), [role="button"]:not(:has(img))'))
            opener = _single_action(candidate.filter(visible=True), "menu ba chấm trên ảnh", wait=False)
            if opener is not None:
                break
    if opener is None:
        raise DownloadControlMissing("Tải ảnh • không thấy nút tải đầy đủ trên đúng ảnh; không mở trình sửa ảnh")

    menu = _image_menu(opener, menus)
    action = _single_action(_download_actions(menu, menu=True), "lệnh tải trong menu")
    if action is None:
        # The image menu currently labels its original download just “Tải
        # xuống”. A generic download elsewhere must never match.
        def entries(name):
            return menu.get_by_role("menuitem", name=name).or_(
                menu.get_by_role("button", name=name)
            ).or_(menu.get_by_role("link", name=name)).filter(visible=True)
        if all(entries(marker).count() == 1 for marker in (IMAGE_COPY, IMAGE_SHARE, IMAGE_ANIMATE)):
            action = _single_action(entries(MENU_DOWNLOAD), "lệnh tải trong menu ảnh", wait=False)
    if action is None:
        raise DownloadControlMissing("Tải ảnh • menu của ảnh không có lệnh tải bản đầy đủ")
    return action


def download(page, destination, src, normalize, validate):
    """Download only the full-size result of the latest Gemini image request."""
    path = Path(destination)
    guard(page, "Tải ảnh")
    responses = latest_responses(page)
    matching = [block for block in responses.all() if src in candidates(block)]
    if len(matching) != 1 or set(candidates(responses)) != {src}:
        raise Paused("Tải ảnh • không còn xác định được đúng ảnh")
    turn = matching[0]
    imgs = turn.locator("img:visible")
    index = imgs.evaluate_all("(imgs, src) => imgs.findIndex(i => (i.currentSrc || i.src) === src)", src)
    if index < 0:
        raise Paused("Tải ảnh • ảnh đã thay đổi")
    phase = "định vị nút tải"
    try:
        target = imgs.nth(index)
        try:
            action = _full_size_action(page, turn, target)
        except DownloadControlMissing:
            if not os.environ.get(STOP_FILE_ENV):
                raise
            original_chat = page.url
            try:
                page.bring_to_front()
            except Error:
                pass
            print("\nMANUAL_ACTION_REQUIRED")
            print("Gemini • Tải ảnh • giữ nguyên cuộc trò chuyện và ảnh đã tạo. Không gửi lại lệnh.", flush=True)
            print("Bấm Tiếp tục để dò lại nút tải của đúng ảnh, hoặc bấm Dừng.", flush=True)
            try:
                wait_for_continue("Chờ kiểm tra nút tải Gemini... ")
            except EOFError as exc:
                raise Paused("Tải ảnh • mất kết nối với ứng dụng") from exc
            check_stop_requested()
            if page.url != original_chat or set(candidates(latest_responses(page))) != {src}:
                raise Paused("Tải ảnh • đã rời cuộc trò chuyện hoặc ảnh đã thay đổi")
            action = _full_size_action(page, turn, target)
        # Do not click a stale turn after menu/hover or re-submit anything.
        check_stop_requested()
        if target.evaluate("(img) => img.currentSrc || img.src", timeout=DOWNLOAD_CLICK_TIMEOUT) != src or set(candidates(latest_responses(page))) != {src}:
            raise Paused("Tải ảnh • kết quả đã đổi, không bấm tải")
        with tempfile.TemporaryDirectory(dir=path.parent) as folder:
            raw, png = Path(folder) / "raw", Path(folder) / "verified.png"
            with page.expect_download(timeout=DOWNLOAD_EVENT_TIMEOUT) as event:
                phase = "bấm nút tải"
                action.click(timeout=DOWNLOAD_CLICK_TIMEOUT)
                phase = "chờ Chrome bắt đầu tải"
            phase = "lưu và kiểm tra ảnh"
            event.value.save_as(str(raw))
            png.write_bytes(normalize(raw.read_bytes()))
            if not validate(png):
                raise ValueError("PNG không hợp lệ")
            check_stop_requested()
            os.replace(png, path)
    except (Error, OSError, ValueError) as exc:
        raise Paused(f"Tải ảnh • lỗi ở bước {phase} ({type(exc).__name__}); giữ nguyên tệp cũ") from exc
    return True
