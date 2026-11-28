"""完整性閘：擋掉「沒說完」的洩漏，且不誤殺真人句。

三條都是線上真實案例（見 docs/group_chat_audit_and_optimization.md）：
  06:06:48 小小  「新增能力 HTML：」          ← 冒號收尾無正文（公告腔）
  06:41:22 小天後「規範 - 繁體中文輸出」       ← 名詞-破折號-名詞（標籤）
  06:19:57 RICH  「麼大不是要誇我吧」          ← 首字脫落（這麼→麼）
既有閘全放行：字數夠（9 字）、無 Markdown、主謂沒斷、無簡體、無性別詞。
"""

from app.text_guard import is_incomplete_leak


# ---- 必須擋下（真實洩漏）----
def test_trailing_colon_is_incomplete():
    bad, reason = is_incomplete_leak("新增能力 HTML：")
    assert bad
    assert reason == "trailing_colon"


def test_trailing_colon_ascii_is_incomplete():
    assert is_incomplete_leak("今日更新:")[0]


def test_label_dash_form_is_incomplete():
    bad, reason = is_incomplete_leak("規範 - 繁體中文輸出")
    assert bad
    assert reason == "label_dash"


def test_dropped_leading_char_is_incomplete():
    bad, reason = is_incomplete_leak("麼大不是要誇我吧")
    assert bad
    assert reason == "dropped_lead"


def test_dropped_lead_yang():
    assert is_incomplete_leak("樣說好了啦")[0]


# ---- 必須放行（真人句對照，誤殺一個都算紅）----
def test_normal_sentence_passes():
    assert not is_incomplete_leak("痛處就是小")[0]


def test_mid_dash_name_passes():
    # 「 - 」是標籤，人名前的普通句子不能誤殺
    assert not is_incomplete_leak("Chen 你這句是羨慕吧")[0]


def test_tilde_tail_passes():
    assert not is_incomplete_leak("你先躺好再來嘴")[0]


def test_question_passes():
    assert not is_incomplete_leak("你是也睡到下午才醒嗎")[0]


def test_gerund_lead_passes():
    # 個/的 之外，「這樣」「那個」在句首是真人講法，不能當脫落
    assert not is_incomplete_leak("那個是不是有點誇張")[0]


def test_label_dash_needs_cjk():
    # 身材數字對是本群典型的報尺寸，不是目錄標籤——坐在唯一出口上，誤殺就直接消失。
    assert not is_incomplete_leak("172 - 58")[0]
    assert not is_incomplete_leak("175-60")[0]


def test_label_dash_with_cjk_still_caught():
    bad, reason = is_incomplete_leak("身高 - 體重")
    assert bad and reason == "label_dash"


def test_empty_is_not_leak():
    # 空字串交給其他閘，這裡不搶判
    assert not is_incomplete_leak("")[0]
