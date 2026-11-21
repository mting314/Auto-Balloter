import argparse
import os
import re
import time
import tomllib
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union
import logging
logger = logging.getLogger()
from enum import Enum
import unicodedata

import certifi
os.environ.setdefault("SSL_CERT_FILE", certifi.where())

from credentials import resolve_credentials
from ios_balloter import _norm_name, match_companion_option, normalize_companions

import undetected_chromedriver as uc
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.remote.webelement import WebElement
from selenium.webdriver.support.wait import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import Select


def xpath_literal(value: str) -> str:
    """Safely quote an arbitrary string for use as an XPath 1.0 string literal."""
    if "'" not in value:
        return f"'{value}'"
    if '"' not in value:
        return f'"{value}"'
    parts = value.split("'")
    return "concat(" + ", \"'\", ".join(f"'{p}'" for p in parts) + ")"


MOBILE_DEVICE_PRESETS: Dict[str, Dict[str, Any]] = {
    "iPhone 15 Pro": {
        "width": 393,
        "height": 852,
        "pixelRatio": 3.0,
        "userAgent": (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
        ),
        "platform": "iPhone",
        "vendor": "Apple Computer, Inc.",
        "maxTouchPoints": 5,
        "userAgentMetadata": {
            "mobile": True,
            "platform": "iOS",
            "platformVersion": "17.5.0",
            "architecture": "",
            "model": "iPhone",
        },
    },
    "Pixel 8": {
        "width": 412,
        "height": 915,
        "pixelRatio": 2.625,
        "userAgent": (
            "Mozilla/5.0 (Linux; Android 14; Pixel 8) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36"
        ),
        "platform": "Linux armv8l",
        "vendor": "Google Inc.",
        "maxTouchPoints": 5,
        "userAgentMetadata": {
            "brands": [
                {"brand": "Not/A)Brand", "version": "8"},
                {"brand": "Chromium", "version": "126"},
                {"brand": "Google Chrome", "version": "126"},
            ],
            "fullVersionList": [
                {"brand": "Not/A)Brand", "version": "8.0.0.0"},
                {"brand": "Chromium", "version": "126.0.6478.122"},
                {"brand": "Google Chrome", "version": "126.0.6478.122"},
            ],
            "mobile": True,
            "platform": "Android",
            "platformVersion": "14.0.0",
            "architecture": "",
            "model": "Pixel 8",
        },
    },
}


def create_driver(
    mobile_emulation: bool = True,
    device_name: str = "Pixel 8",
    profile_dir: Optional[str] = None,
) -> WebDriver:
    """Create an undetected_chromedriver instance with optional mobile emulation & persistent profile."""
    preset = MOBILE_DEVICE_PRESETS.get(device_name, MOBILE_DEVICE_PRESETS["Pixel 8"])
    options = uc.ChromeOptions()

    if mobile_emulation:
        options.add_argument(f"--user-agent={preset['userAgent']}")
    options.add_argument("--start-maximized")

    user_data_dir: Optional[str] = None
    if profile_dir:
        p = Path(profile_dir).expanduser()
        p.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(p, 0o700)
        except OSError:
            pass
        user_data_dir = str(p)

    # Ensure ChromiumService passes --disable-build-check so minor Chrome/ChromeDriver version skew works
    orig_service_init = webdriver.chromium.service.ChromiumService.__init__

    def _patched_service_init(self, *args, **kwargs):
        service_args = list(kwargs.get("service_args") or [])
        if "--disable-build-check" not in service_args:
            service_args.append("--disable-build-check")
        kwargs["service_args"] = service_args
        orig_service_init(self, *args, **kwargs)

    webdriver.chromium.service.ChromiumService.__init__ = _patched_service_init
    try:
        default_uc_binary = os.path.expanduser(
            "~/Library/Application Support/undetected_chromedriver/undetected_chromedriver"
        )
        driver_exe = default_uc_binary if os.path.exists(default_uc_binary) else None
        driver = uc.Chrome(
            options=options,
            driver_executable_path=driver_exe,
            user_data_dir=user_data_dir,
        )
    finally:
        webdriver.chromium.service.ChromiumService.__init__ = orig_service_init

    try:
        driver.maximize_window()
    except Exception:
        pass

    if mobile_emulation:
        apply_mobile_emulation_cdp(driver, preset)
        logging.info(f"<Mobile Emulation> Enabled preset: {device_name}")

    return driver


def apply_mobile_emulation_cdp(driver: WebDriver, preset: Dict[str, Any]) -> None:
    """Apply CDP overrides for User-Agent, Client Hints, viewport metrics, and touch capability."""
    ua_override: Dict[str, Any] = {
        "userAgent": preset["userAgent"],
        "acceptLanguage": "ja-JP,ja;q=0.9,en-US;q=0.8,en;q=0.7",
        "platform": preset["platform"],
    }
    if "userAgentMetadata" in preset:
        ua_override["userAgentMetadata"] = preset["userAgentMetadata"]

    driver.execute_cdp_cmd("Network.setUserAgentOverride", ua_override)
    driver.execute_cdp_cmd(
        "Emulation.setDeviceMetricsOverride",
        {
            "width": preset["width"],
            "height": preset["height"],
            "deviceScaleFactor": preset["pixelRatio"],
            "mobile": True,
            "screenWidth": preset["width"],
            "screenHeight": preset["height"],
        },
    )


# Thanks ChatGPT
def half_width_to_full_width(text):
    """
    Convert half-width characters to full-width characters.
    
    Parameters:
        text (str): The input string containing half-width characters.
        
    Returns:
        str: A string with full-width characters.
    """
    full_width_text = ''
    for char in text:
        # Check if the character is half-width and convert to full-width
        if unicodedata.east_asian_width(char) == 'Na':  # Narrow (half-width) characters
            code_point = ord(char)
            if 0x21 <= code_point <= 0x7E:  # ASCII printable range
                char = chr(code_point + 0xFEE0)  # Convert to full-width
        full_width_text += char
    return full_width_text


class Status(Enum):
    VALID_CODE = 0
    INVALID_CODE = 1
    USED_CODE = 2


def safe_click(driver: WebDriver, element: WebElement) -> None:
    """Reliably click an element under CDP mobile emulation."""
    driver.execute_script(
        "arguments[0].scrollIntoView({block: 'center', behavior: 'instant'}); arguments[0].click();",
        element,
    )


def safe_fill_input(driver: WebDriver, element: WebElement, text: str) -> None:
    """Reliably fill an input element under CDP mobile emulation."""
    driver.execute_script(
        """
        arguments[0].scrollIntoView({block: 'center', behavior: 'instant'});
        arguments[0].focus();
        arguments[0].value = '';
        """,
        element,
    )
    element.send_keys(text)
    if element.get_attribute("value") != text:
        driver.execute_script(
            """
            arguments[0].value = arguments[1];
            arguments[0].dispatchEvent(new Event('input', { bubbles: true }));
            arguments[0].dispatchEvent(new Event('change', { bubbles: true }));
            """,
            element,
            text,
        )

def get_session_element(driver: WebDriver, session_name: str) -> WebElement:
    elem = WebDriverWait(driver, 10).until(
        EC.element_to_be_clickable(
            (By.LINK_TEXT, "＜{0}＞お申込み".format(session_name))
        )
    )

    return elem


def apply_for_single_session(
    driver: WebDriver, session_name: str, code: str, has_session_selection: bool, **ballot_info
) -> Status:
    if has_session_selection:
        session_button = get_session_element(driver, session_name)
        logging.info(f"<Session> Applying to {session_name}")
        session_button.click()
        WebDriverWait(driver, 10).until(
            EC.all_of(
                EC.presence_of_element_located(
                    (By.XPATH, "//input[@type='text' and @placeholder='シリアルナンバー']")
                ),
                EC.element_to_be_clickable((By.XPATH, "//button[contains(text(),'お申込みへ')]")),
            )
        )
    serial_code_box = WebDriverWait(driver, 10).until(
        EC.presence_of_element_located(
            (By.XPATH, "//input[@type='text' and @placeholder='シリアルナンバー']")
        )
    )

    logging.info("<Status> Filling code")
    safe_fill_input(driver, serial_code_box, code)

    apply_button = driver.find_element(By.XPATH, "//button[contains(text(),'お申込みへ')]")
    safe_click(driver, apply_button)

    # Waiting until the new page loads or an error message pops out
    WebDriverWait(driver, 10).until(
        EC.any_of(
            EC.element_to_be_clickable((By.XPATH, "//button[text()='次へ' and @data-title]")),
            EC.presence_of_element_located(
                (
                    By.XPATH,
                    "//div[@name='ninsho_key_whole_error_info']/p[contains(text(),'ません')]",
                )
            ),
        )
    )

    # Figure out if there is an error message
    try:
        error_message = driver.find_element(
            By.XPATH,
            "//div[@name='ninsho_key_whole_error_info']/p[contains(text(),'ません')]",
        )
        if error_message:
            error_msg = error_message.text
            if "利用回数を超えた" in error_msg:
                return Status.USED_CODE
            elif "正しくありません" in error_msg:
                return Status.INVALID_CODE
    except Exception:
        pass

    # If multiple tour stops appear after serial entry (e.g. 東京公演 / 愛知公演 / 福岡公演), pick the matching stop's 次へ button
    matching_next_buttons = []
    if session_name and session_name != "All":
        session_lit = xpath_literal(session_name)
        matching_next_buttons = driver.find_elements(
            By.XPATH,
            f"(//*[contains(text(),{session_lit})]/following::button[text()='次へ' and @data-title])[1]",
        )
    if matching_next_buttons:
        apply_button = matching_next_buttons[0]
        logging.info(f"<Session> Selecting post-serial tour stop: {session_name}")
    else:
        apply_button = WebDriverWait(driver, 10).until(
            EC.element_to_be_clickable((By.XPATH, "//button[text()='次へ' and @data-title]"))
        )

    time.sleep(1.5)
    safe_click(driver, apply_button)

    # Some events open a terms agreement modal (各種注意事項に同意します); others navigate directly to sp.atom.eplus.jp
    WebDriverWait(driver, 10).until(
        EC.any_of(
            EC.url_contains("atom.eplus.jp"),
            EC.element_to_be_clickable(
                (By.XPATH, "//label[contains(text(),'各種注意事項に同意します')]")
            ),
        )
    )

    if "atom.eplus.jp" not in driver.current_url:
        checkbox = driver.find_element(
            By.XPATH, "//label[contains(text(),'各種注意事項に同意します')]"
        )
        safe_click(driver, checkbox)

        modal_submit = WebDriverWait(driver, 10).until(
            EC.element_to_be_clickable(
                (By.XPATH, "//button[text()='次へ' and @type='submit']")
            )
        )
        safe_click(driver, modal_submit)

    WebDriverWait(driver, 15).until(EC.url_contains("atom.eplus.jp"))
    time.sleep(1.5)
    return Status.VALID_CODE


def login(
    driver: WebDriver,
    username: str,
    password: str,
    interactive: bool = False,
) -> None:
    WebDriverWait(driver, 15).until(
        EC.any_of(
            EC.presence_of_element_located((By.XPATH, "//a[contains(text(),'ログイン画面へ')]")),
            EC.presence_of_element_located((By.ID, "loginId")),
            EC.presence_of_element_located((By.XPATH, "//select[option[contains(text(),'選択して')]]")),
        )
    )
    if driver.find_elements(By.XPATH, "//select[option[contains(text(),'選択して')]]"):
        logging.info("<Login> Already logged in on sp.atom.eplus.jp.")
        return

    if interactive:
        logging.info(f"<Login> Interactive mode waiting for user at URL={driver.current_url}")
        print(
            "\n>>> [ACTION REQUIRED] In the opened Chrome window, please click 'ログイン画面へ' and sign in with your E+ email & password (waiting up to 180s)... <<<",
            flush=True,
        )
        saw_auth = {"flag": False}

        def _is_post_login_ready(drv: WebDriver) -> bool:
            try:
                url = drv.current_url or ""
                if "member.eplus.jp" in url:
                    saw_auth["flag"] = True
                    return False
                if "atom.eplus.jp" in url:
                    has_login_link = (
                        len(drv.find_elements(By.XPATH, "//a[contains(text(),'ログイン画面へ')]")) > 0
                    )
                    if saw_auth["flag"] and not has_login_link:
                        return True
                    if len(drv.find_elements(By.TAG_NAME, "select")) > 0:
                        return True
                return False
            except Exception:
                return False

        WebDriverWait(driver, 180).until(_is_post_login_ready)
        logging.info(f"<Login> Interactive login completed; returned to URL={driver.current_url}")
        return

    login_links = driver.find_elements(By.XPATH, "//a[contains(text(),'ログイン画面へ')]")
    if login_links:
        WebDriverWait(driver, 15).until(
            lambda drv: drv.execute_script("return document.readyState === 'complete';")
        )
        safe_click(driver, login_links[0])

    username_form = WebDriverWait(driver, 15).until(
        EC.presence_of_element_located((By.ID, "loginId"))
    )
    safe_fill_input(driver, username_form, username)

    password_form = WebDriverWait(driver, 15).until(
        EC.presence_of_element_located((By.ID, "loginPassword"))
    )
    safe_fill_input(driver, password_form, password)

    login_button = WebDriverWait(driver, 15).until(
        EC.presence_of_element_located((By.ID, "idPwLogin"))
    )
    safe_click(driver, login_button)


def get_ticket_select_elements(driver: WebDriver) -> List[WebElement]:
    """Return the ticket-quantity <select> elements for both desktop table and mobile stacked DOMs."""
    desktop_selects = driver.find_elements(
        By.XPATH, "//div[contains(@class,'select-area')]//tr/td[3]//select"
    )
    if desktop_selects:
        return desktop_selects

    # Fallback for mobile layout where selects are not inside td[3]
    return driver.find_elements(
        By.XPATH,
        "//div[contains(@class,'select-area')]//select[not(option[contains(text(),'選択して')])]",
    )


def safe_select_by_index(driver: WebDriver, select_el: WebElement, index: int) -> None:
    """Select an <option> by index reliably under CDP mobile emulation."""
    try:
        Select(select_el).select_by_index(index)
    except Exception:
        pass
    selected_idx = driver.execute_script("return arguments[0].selectedIndex;", select_el)
    if selected_idx != index:
        driver.execute_script(
            """
            arguments[0].selectedIndex = arguments[1];
            arguments[0].dispatchEvent(new Event('input', { bubbles: true }));
            arguments[0].dispatchEvent(new Event('change', { bubbles: true }));
            """,
            select_el,
            index,
        )


def ballot_with_goods(
    driver: WebDriver,
    with_goods: bool = False,
    is_pair: bool = False,
    seat_type: Optional[str] = None,
    goods_keyword: Optional[str] = None,
) -> None:
    keyword = goods_keyword or seat_type
    if keyword:
        kw_lit = xpath_literal(keyword)
        xpath = (
            f"//div[contains(@class,'select-area')]//select[option[contains(text(),{kw_lit})]]"
            f" | //tr/td[3]//select[option[contains(text(),{kw_lit})]]"
            f" | //select[option[contains(text(),{kw_lit})]]"
        )
    elif with_goods:
        xpath = (
            "//div[contains(@class,'select-area')]//select[option[contains(text(),'グッズ付き')]]"
            " | //tr/td[3]//select[option[contains(text(),'グッズ付き')]]"
            " | //select[option[contains(text(),'グッズ付き')]]"
        )
    else:
        xpath = (
            "//div[contains(@class,'select-area')]//select[option[contains(text(),'グッズなし') or contains(text(),'グッズ無し')]]"
            " | //tr/td[3]//select[option[contains(text(),'グッズなし') or contains(text(),'グッズ無し')]]"
            " | //select[option[contains(text(),'グッズなし') or contains(text(),'グッズ無し')]]"
        )

    ticket_option = WebDriverWait(driver, 10).until(
        EC.presence_of_element_located((By.XPATH, xpath))
    )
    safe_select_by_index(driver, ticket_option, int(is_pair) + 1)


def ballot_without_goods(driver: WebDriver, is_pair: bool = False) -> None:
    ticket_selects = get_ticket_select_elements(driver)
    if ticket_selects:
        ticket_option = ticket_selects[0]
    else:
        ticket_option = WebDriverWait(driver, 10).until(
            EC.presence_of_element_located((By.XPATH, "//tr/td[3]//select"))
        )

    safe_select_by_index(driver, ticket_option, int(is_pair) + 1)


def get_number_of_selects(driver: WebDriver) -> int:
    return len(get_ticket_select_elements(driver))


def fill_ballot_info(
    driver: WebDriver,
    with_goods: bool,
    is_pair: bool,
    seat_type: Optional[str] = None,
    goods_keyword: Optional[str] = None,
) -> bool:
    """Fills in the options on the first page after you log in.

    Returns a boolean describing whether you can apply with goods or not."""
    select_count = len(driver.find_elements(By.TAG_NAME, "select"))
    logging.info(f"<Ballot Page> URL={driver.current_url} selects_count={select_count}")

    day_option = WebDriverWait(driver, 30).until(
        EC.presence_of_element_located(
            (
                By.XPATH,
                "//tr/td[2]//select[option[contains(text(),'選択して')]]"
                " | //div[contains(@class,'select-area')]//select[option[contains(text(),'選択して')]]"
                " | //select[option[contains(text(),'選択して')]]",
            )
        )
    )
    safe_select_by_index(driver, day_option, 1)

    num_selects = get_number_of_selects(driver)
    can_apply_with_goods = num_selects >= 2 or bool(seat_type) or bool(goods_keyword)

    if can_apply_with_goods:
        ballot_with_goods(
            driver, with_goods, is_pair, seat_type=seat_type, goods_keyword=goods_keyword
        )
    else:
        ballot_without_goods(driver, is_pair)

    submit_button = WebDriverWait(driver, 10).until(
        EC.element_to_be_clickable(
            (
                By.XPATH,
                "//span[@id='enter-bt-zumi']/a[contains(text(),'申込み')]"
                " | //a[text()='申込み']"
                " | //button[contains(text(),'申込み')]",
            )
        )
    )
    safe_click(driver, submit_button)

    return can_apply_with_goods


def select_delivery_method(driver: WebDriver, delivery_method: str = "sumachike") -> None:
    """Select delivery radio option ('sumachike', 'セブン-イレブン', 'ファミリーマート', or 'default')."""
    if not delivery_method or delivery_method.lower() == "default":
        return

    target = "スマチケ" if delivery_method.lower() == "sumachike" else delivery_method
    t_lit = xpath_literal(target)
    xpath = (
        f"//label[contains(.,{t_lit})]//input[@type='radio']"
        f" | //tr[contains(.,{t_lit})]//input[@type='radio']"
        f" | //li[contains(.,{t_lit})]//input[@type='radio']"
    )
    if target == "スマチケ":
        xpath += " | //div[contains(@class,'uketori') or contains(@class,'receive') or contains(@class,'sumachike')]//input[@type='radio']"

    radios = driver.find_elements(By.XPATH, xpath)
    if radios:
        radio = radios[0]
        if not radio.is_selected():
            safe_click(driver, radio)
        logging.info(f"<Delivery> Selected {target} radio option.")
    else:
        logging.info(f"<Delivery> No explicit {target} radio toggle found (likely pre-selected/fixed).")


def fill_payment_info(driver: WebDriver, delivery_method: str = "sumachike") -> None:
    conbini_option = WebDriverWait(driver, 15).until(
        EC.presence_of_element_located(
            (
                By.XPATH,
                "//div[@class='con']//input[@type='radio']"
                " | //label[contains(.,'コンビニ')]//input[@type='radio']"
                " | //tr[contains(.,'コンビニ')]//input[@type='radio']",
            )
        )
    )

    safe_click(driver, conbini_option)
    select_delivery_method(driver, delivery_method)

    submit_button = WebDriverWait(driver, 15).until(
        EC.presence_of_element_located(
            (
                By.XPATH,
                "//span[contains(@class,'enter-bt')]//a[contains(text(),'次へ')]"
                " | //a[text()='次へ']"
                " | //button[contains(text(),'次へ')]",
            )
        )
    )
    safe_click(driver, submit_button)


def has_goods_ballot(driver: WebDriver) -> bool:
    try:
        WebDriverWait(driver, 10).until(
            EC.visibility_of_element_located((By.XPATH, "//div[@class='enq-info']"))
        )
        return True
    except Exception:
        return False


def fill_goods_info(
    driver: WebDriver,
    shipping_info: Optional[List[str]] = None,
) -> None:
    body = driver.find_element(
        By.XPATH, "//div[@class='enq-info']//div[@class='cont-block']"
    )
    forms = body.find_elements(By.XPATH, ".//fieldset")
    with_goods = bool(shipping_info)
    for idx, form in enumerate(forms):
        if idx == 0:
            # If with_goods is true we need to click the 0th button ("I verified")
            form.find_elements(By.TAG_NAME, "input")[int(not with_goods)].click()
        elif idx == 1:
            # If with_goods is true we need to click the 1st button ("I didn't verify")
            form.find_elements(By.TAG_NAME, "input")[int(with_goods)].click()
        elif idx == 3 or idx == 4:
            # Half-width fields (phone number and postal code)
            inp = form.find_element(By.TAG_NAME, "input")
            if not shipping_info:
                inp.send_keys("0")
            else:
                inp.send_keys(shipping_info[idx - 2])
        else:
            # Full-width fields
            inp = form.find_element(By.TAG_NAME, "input")
            if not shipping_info:
                inp.send_keys("０")
            else:
                full_width_info = half_width_to_full_width(shipping_info[idx - 2])
                inp.send_keys(full_width_info)


_COMPANION_SELECT_XPATH = (
    "//select[option[contains(text(),'同行者') and contains(text(),'選択')]]"
    " | //select[option[contains(text(),'来場者') and contains(text(),'選択')]]"
)


def fill_renban_info(
    driver: WebDriver,
    renban: Any,
) -> Tuple[bool, str]:
    """Fill 同行者 dropdown(s) using shared NFKC matching, or fail safely before submitting."""
    companions = normalize_companions(renban)
    selects = driver.find_elements(By.XPATH, _COMPANION_SELECT_XPATH)

    if not companions:
        if selects:
            return False, "COMPANION_REQUIRED: this ballot asks for 同行者 but no Renban was configured"
        return True, "NO_COMPANION"

    if not selects:
        return False, (
            "COMPANION_SELECTOR_NOT_FOUND: Renban configured but this page has no 同行者 selector "
            "(Sumachike ballots distribute tickets after winning; set Renban = 0)"
        )
    if len(companions) > len(selects):
        return False, f"Configured {len(companions)} companions but page has {len(selects)} 同行者 slot(s)"

    chosen_labels: List[str] = []
    for idx, comp in enumerate(companions):
        sel_el = selects[idx]
        sel = Select(sel_el)
        option_pairs = [
            (opt_idx, opt.text.strip())
            for opt_idx, opt in enumerate(sel.options)
            if opt.text.strip() and "選択してください" not in opt.text
        ]
        labels = [lbl for _, lbl in option_pairs]
        chosen = match_companion_option(labels, comp)
        if not chosen:
            return False, f"No unique registered companion matching {comp!r} (options: {len(labels)})"
        target_opt_idx = next(opt_idx for opt_idx, lbl in option_pairs if lbl == chosen)
        safe_select_by_index(driver, sel_el, target_opt_idx)
        chosen_labels.append(chosen)
        logging.info(f"<Renban> 同行者{idx + 1} -> {chosen}")

    return True, " / ".join(chosen_labels)


def _extract_desktop_receipt(page_text: str) -> str:
    m = re.search(r"受付番号[ \u3000]*[：:][ \u3000]*([A-Za-z0-9-]+)", page_text or "")
    if m:
        return f"受付番号: {m.group(1)}"
    return "(check completion email / 申込み履歴)"


def _verify_completion(driver: WebDriver, timeout: float = 15.0) -> Tuple[bool, str]:
    """Wait for 申込完了 confirmation on the final page (confirming 同意して申込み is gone)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            body_text = driver.find_element(By.TAG_NAME, "body").text
            has_submit = bool(
                driver.find_elements(
                    By.XPATH,
                    "//a[contains(text(),'同意して申込み')] | //button[contains(text(),'同意して申込み')]",
                )
            )
            if (
                ("申込みが完了しました" in body_text or "申込完了" in body_text or "受付番号" in body_text)
                and not has_submit
            ):
                return True, _extract_desktop_receipt(body_text)
        except Exception:
            pass
        time.sleep(0.8)
    return False, "Did not see 申込完了 confirmation on final page"


class DesktopChromeAutomator:
    """Desktop Chrome backend sharing IOSSafariAutomator's apply_single()/logout() interface."""

    def __init__(
        self,
        mobile_emulation: bool = False,
        device_name: str = "Pixel 8",
        interactive_login: bool = True,
        profile_dir: Optional[str] = None,
    ):
        self.mobile_emulation = mobile_emulation
        self.device_name = device_name
        self.interactive_login = interactive_login
        self.profile_dir = profile_dir
        self.driver = create_driver(
            mobile_emulation=mobile_emulation,
            device_name=device_name,
            profile_dir=profile_dir,
        )

    def __enter__(self) -> "DesktopChromeAutomator":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        try:
            self.driver.quit()
        except Exception:
            pass

    def logout(self) -> None:
        logging.info("<Desktop Auth> Logging out of member.eplus.jp and clearing cookies")
        try:
            self.driver.get("https://member.eplus.jp/logout")
            time.sleep(1.5)
        except Exception:
            pass
        self.driver.delete_all_cookies()

    def screenshot(self, path: str) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.driver.save_screenshot(path)

    def apply_single(
        self,
        entry_url: str,
        code: str,
        session_name: str,
        seat_keyword: str = "一般指定席",
        goods_keyword: str = "特製グッズ無し",
        quantity: int = 2,
        username: Optional[str] = None,
        password: Optional[str] = None,
        screenshot_prefix: Optional[str] = None,
        dry_run: bool = False,
        companions: Optional[List[Any]] = None,
        delivery_keyword: str = "default",
        shipping_info: Optional[List[str]] = None,
    ) -> Tuple[bool, str]:
        driver = self.driver
        norm_companions = normalize_companions(companions)
        if norm_companions and len(norm_companions) != quantity - 1:
            return False, (
                f"CONFIG_ERROR: {len(norm_companions)} companion(s) configured for Quantity={quantity}; "
                "a renban application needs exactly Quantity - 1 companions"
            )

        driver.get(entry_url)
        sessions = driver.find_elements(By.XPATH, "//div[@class='page-content']//a")
        sessions_name = [s.text[1:-5] for s in sessions if s.text.startswith("＜")]
        has_session_selection = bool(sessions_name)

        ballot_status = apply_for_single_session(driver, session_name, code, has_session_selection)
        if ballot_status == Status.INVALID_CODE:
            return False, "INVALID_CODE"
        if ballot_status == Status.USED_CODE:
            return False, "USED_CODE"

        login(
            driver,
            username or "",
            password or "",
            interactive=self.interactive_login,
        )

        want_goods = bool(shipping_info)
        pair = quantity >= 2 or bool(norm_companions)
        can_apply_with_goods = fill_ballot_info(
            driver,
            want_goods,
            pair,
            seat_type=seat_keyword,
            goods_keyword=goods_keyword,
        )
        fill_payment_info(driver, delivery_method=delivery_keyword)

        ok, renban_info = fill_renban_info(driver, norm_companions)
        if not ok:
            return False, renban_info
        if norm_companions:
            # Some receptions place 同行者 on an intermediate page with a 次へ button
            if not driver.find_elements(
                By.XPATH, "//a[contains(text(),'同意して申込み')] | //button[contains(text(),'同意して申込み')]"
            ):
                next_btns = driver.find_elements(
                    By.XPATH, "//span[contains(@class,'enter-bt')]//a[contains(text(),'次へ')] | //a[text()='次へ']"
                )
                if next_btns:
                    safe_click(driver, next_btns[0])
                    time.sleep(2.0)

        if can_apply_with_goods and has_goods_ballot(driver):
            fill_goods_info(driver, shipping_info)

        confirm_checkbox = WebDriverWait(driver, 15).until(
            EC.presence_of_element_located(
                (
                    By.XPATH,
                    "//td[@class='checkbox-area']//label[text()='内容を確認しました']/preceding-sibling::input[@type='checkbox']"
                    " | //label[contains(text(),'内容を確認しました')]/preceding-sibling::input[@type='checkbox']"
                    " | //label[contains(text(),'内容を確認しました')]",
                )
            )
        )
        safe_click(driver, confirm_checkbox)

        submit_button = WebDriverWait(driver, 15).until(
            EC.presence_of_element_located(
                (
                    By.XPATH,
                    "//span[@id='apply-button-area']//a[contains(text(),'同意して申込み')]"
                    " | //a[contains(text(),'同意して申込み')]"
                    " | //button[contains(text(),'同意して申込み')]",
                )
            )
        )

        if dry_run:
            if screenshot_prefix:
                self.screenshot(f"{screenshot_prefix}_{code}_{session_name}_dryrun.png")
            print(
                f"[DRY RUN] Ready to submit Code={code}, Session={session_name} (stopped before 同意して申込み)",
                flush=True,
            )
            return True, "DRY_RUN_READY"

        safe_click(driver, submit_button)
        ok_done, receipt = _verify_completion(driver, timeout=15.0)
        if screenshot_prefix:
            self.screenshot(f"{screenshot_prefix}_{code}_{session_name}.png")
        if ok_done:
            logging.info(f"<Application Successful> Code {code}: {session_name} ({receipt})")
            print(f"[SUCCESS] Completed ballot application for Code={code}, Session={session_name} ({receipt})", flush=True)
            return True, receipt
        return False, receipt


def start_single_ballot_process(
    automator: DesktopChromeAutomator,
    entry_url: str,
    delivery_method: str = "default",
    dry_run: bool = False,
    screenshot_prefix: Optional[str] = None,
    pairs: Optional[List[str]] = None,
    companion_usage: Optional[set] = None,
    allow_duplicate_companion: bool = False,
    **ballot_info,
) -> List[Tuple[str, str, bool, str]]:
    driver = automator.driver
    default_companions = normalize_companions(ballot_info.get("Renban"))
    quantity = int(ballot_info.get("Quantity", 2 if default_companions else 1))
    shipping_info = ballot_info.get("ShippingInfo") or ballot_info.get("GoodsInfo")
    seat_type = ballot_info.get("SeatKeyword") or ballot_info.get("SeatType") or "一般指定席"
    goods_keyword = ballot_info.get("GoodsKeyword") or "特製グッズ無し"
    username, password = resolve_credentials(ballot_info.get("Credentials"))

    jobs: List[Tuple[str, str, List[Any]]] = []
    if pairs:
        for item in pairs:
            parts = item.split(":", 2)
            if len(parts) < 2:
                raise ValueError(
                    f"Invalid --pairs entry (expected CODE:SESSION[:COMPANION]): {item!r}"
                )
            comps = normalize_companions(parts[2]) if len(parts) == 3 else default_companions
            jobs.append((parts[0], parts[1], comps))
    else:
        available_codes = list(ballot_info["Codes"])
        sessions_cfg = ballot_info["Sessions"]
        if isinstance(sessions_cfg, list):
            sessions_to_apply_to: Any = set(sessions_cfg)
        elif isinstance(sessions_cfg, str) and sessions_cfg != "All":
            sessions_to_apply_to = {sessions_cfg}
        else:
            sessions_to_apply_to = "All"

        driver.get(entry_url)
        sessions = driver.find_elements(By.XPATH, "//div[@class='page-content']//a")
        sessions_name = [session.text[1:-5] for session in sessions if session.text.startswith("＜")]
        if not sessions_name:
            sessions_name = list(sessions_cfg) if isinstance(sessions_cfg, list) else [sessions_cfg]

        for code in available_codes:
            for session_name in sessions_name:
                if sessions_to_apply_to == "All" or session_name in sessions_to_apply_to:
                    jobs.append((code, session_name, default_companions))

    usage = companion_usage if companion_usage is not None else set()
    results: List[Tuple[str, str, bool, str]] = []
    attempted_code_status: dict[str, list[str]] = {}

    for code, session_name, comps in jobs:
        attempted_code_status.setdefault(code, [])
        logging.info(f"<Application Started> Code: {code} Session: {session_name}")

        dups = [c for c in comps if (session_name, _norm_name(str(c))) in usage]
        if dups and not allow_duplicate_companion:
            info = (
                f"DUPLICATE_COMPANION: {dups} already used for {session_name} in this run "
                "(pass --allow-duplicate-companion to override)"
            )
            attempted_code_status[code].append(f"Skipped {session_name}: {info}")
            results.append((code, session_name, False, info))
            continue

        # Stay logged in across codes/sessions for the same account (do not wipe cookies!)
        ok, info = automator.apply_single(
            entry_url=entry_url,
            code=code,
            session_name=session_name,
            seat_keyword=seat_type,
            goods_keyword=goods_keyword,
            quantity=quantity,
            username=username,
            password=password,
            screenshot_prefix=screenshot_prefix,
            dry_run=dry_run,
            companions=comps,
            delivery_keyword=delivery_method,
            shipping_info=shipping_info,
        )
        if ok:
            usage.update((session_name, _norm_name(str(c))) for c in comps)
            attempted_code_status[code].append(f"{'DryRun' if dry_run else 'Successful'} {session_name}")
        else:
            attempted_code_status[code].append(f"Failed {session_name}: {info}")
        results.append((code, session_name, ok, info))

    logging.info("---Process Complete---")
    for code, status in attempted_code_status.items():
        logging.info(f"{code}: {status}")
    logging.info("---End of Report---")
    return results


def verify_mobile_fingerprint(driver: WebDriver, url: Optional[str] = None) -> None:
    """Verify the active mobile emulation properties inside the browser."""
    target_url = url or "https://eplus.jp/"
    driver.get(target_url)
    fingerprint = driver.execute_script(
        """
        return {
            url: window.location.href,
            userAgent: navigator.userAgent,
            platform: navigator.platform,
            vendor: navigator.vendor,
            maxTouchPoints: navigator.maxTouchPoints,
            hasOntouchstart: 'ontouchstart' in window,
            innerWidth: window.innerWidth,
            innerHeight: window.innerHeight,
            devicePixelRatio: window.devicePixelRatio,
            userAgentDataMobile: navigator.userAgentData ? navigator.userAgentData.mobile : null
        };
        """
    )
    print("Mobile Emulation Fingerprint:", fingerprint)
    logging.info(f"<Mobile Verification> {fingerprint}")


def main() -> None:
    parser = argparse.ArgumentParser(description="E+ Auto-Balloter (Desktop Chrome / Mobile Emulation)")
    parser.add_argument("--config", default="config.toml", help="Path to config.toml")
    parser.add_argument(
        "--desktop",
        action="store_true",
        help="Disable mobile emulation and force desktop browser mode",
    )
    parser.add_argument(
        "--device",
        default=None,
        choices=list(MOBILE_DEVICE_PRESETS.keys()),
        help="Override mobile device preset",
    )
    parser.add_argument(
        "--verify-mobile",
        action="store_true",
        help="Launch browser, print mobile fingerprint on the configured URL, and exit",
    )
    parser.add_argument(
        "--interactive-login",
        action="store_true",
        help="Pause at member.eplus.jp/auth so you can complete login/OTP manually in the browser window",
    )
    parser.add_argument(
        "--profile-dir",
        default=None,
        help="Optional persistent Chrome profile dir (e.g. ~/.cache/auto-balloter/chrome-profile)",
    )
    parser.add_argument(
        "--pairs",
        nargs="*",
        default=None,
        help="Optional explicit CODE:SESSION[:COMPANION] jobs (e.g. abc12345:昼公演:'Taro Tanaka')",
    )
    parser.add_argument(
        "--account-index",
        type=int,
        default=0,
        help="0-based [[Ballots]] index to use when --pairs is supplied (default: 0)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fill everything (incl. 同行者) but stop before clicking 同意して申込み",
    )
    parser.add_argument(
        "--screenshot-prefix",
        default=None,
        help="Optional path prefix to save completion / dry-run screenshots",
    )
    parser.add_argument(
        "--allow-duplicate-companion",
        action="store_true",
        help="Allow the same companion in more than one application for the same show in one run",
    )
    args = parser.parse_args()

    with open(args.config, "rb") as fd:
        config = tomllib.load(fd)

    logging.basicConfig(
        filename="apply.log",
        level=logging.INFO,
        format="%(asctime)s %(message)s",
        filemode="a"
    )

    mobile_emulation = False if args.desktop else config.get("MobileEmulation", True)
    device_name = args.device or config.get("MobileDevice", "Pixel 8")
    delivery_method = config.get("DeliveryMethod", "default" if args.desktop else "sumachike")

    ballots = config["Ballots"]
    if args.pairs:
        if not (0 <= args.account_index < len(ballots)):
            raise ValueError(
                f"--account-index {args.account_index} out of range for {len(ballots)} [[Ballots]] entries"
            )
        ballots = [ballots[args.account_index]]

    all_results: List[Tuple[str, str, bool, str]] = []
    companion_usage: set = set()
    previous_username: Optional[str] = None

    with DesktopChromeAutomator(
        mobile_emulation=mobile_emulation,
        device_name=device_name,
        interactive_login=args.interactive_login,
        profile_dir=args.profile_dir,
    ) as auto:
        if args.verify_mobile:
            verify_mobile_fingerprint(auto.driver, config.get("URL"))
            return

        for ballot_info in ballots:
            username, _ = resolve_credentials(ballot_info.get("Credentials"))
            if previous_username is not None and username != previous_username:
                auto.logout()
            previous_username = username

            res = start_single_ballot_process(
                auto,
                config["URL"],
                delivery_method=delivery_method,
                dry_run=args.dry_run,
                screenshot_prefix=args.screenshot_prefix,
                pairs=args.pairs,
                companion_usage=companion_usage,
                allow_duplicate_companion=args.allow_duplicate_companion,
                **ballot_info,
            )
            all_results.extend(res)

    print("\n=== Summary ===", flush=True)
    for code, stop, ok, info in all_results:
        print(f"  {code} -> {stop}: {'OK' if ok else 'FAILED'} | {info}", flush=True)


if __name__ == "__main__":
    main()
