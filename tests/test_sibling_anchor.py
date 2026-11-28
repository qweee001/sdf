"""接同伴的回合必須有錨點（連發第二則塌陷的根治）。

線上證據：一輪裡第二則水軍 27 次中 13 次出缺陷（48%），因為提示詞主體是
「接真人那句」，上一則換成姊妹時只有「優先吐槽」的態度、沒有可接的落點，
模型就退化出「新增能力 HTML：」「規範 - 繁體中文輸出」這種標籤腔。
修法：上一則是姊妹時，把她那句的具體詞與暱稱餵回去，要求接她的詞或另起小事。
"""

from app.reply_hints import social_dynamics_hint


def test_sibling_prev_row_gives_named_anchor():
    history = [
        {"role": "user", "sender_name": "兜兜", "content": "你們還不如人家森森勇敢呢"},
        {"role": "assistant", "sender_name": "小天後", "content": "你先躺好再來嘴"},
    ]
    out = social_dynamics_hint(history, persona_name="RICH")
    # 必須點名上一則的姊妹，並要求接她的具體詞（不是只給態度）
    assert "小天後" in out
    assert "你先躺好再來嘴" in out
    assert "接" in out and "吐槽" in out


def test_sibling_anchor_forbids_label_form():
    history = [
        {"role": "assistant", "sender_name": "Chen", "content": "你不累我倒先癱了"},
    ]
    out = social_dynamics_hint(history, persona_name="小小")
    assert "Chen" in out
    assert "你不累我倒先癱了" in out
    assert "冒號" in out


def test_human_prev_row_unchanged():
    history = [
        {"role": "user", "sender_name": "兜兜", "content": "就是要不是我阿公的奶奶生了我早幹兜兜了"},
    ]
    out = social_dynamics_hint(history, persona_name="小小")
    # 上一則是真人：仍走「沒爆點可只回表情」那條，不注入姊妹錨
    assert "姊妹說的" not in out


def test_self_prev_row_does_not_tell_bot_to_roast_itself():
    # 多 worker 共享 history，末行有時是本號自己剛落地的那則；
    # 這是最容易叫機器人「反嗆自己」的路徑（B7），必須排除姊妹錨。
    history = [
        {"role": "user", "sender_name": "兜兜", "content": "你們看這張"},
        {"role": "assistant", "sender_name": "小小", "content": "剛剝橘子 我看就是想換"},
    ]
    out = social_dynamics_hint(history, persona_name="小小")
    assert "姊妹說的" not in out
    assert "剛剝橘子" not in out
    assert "自己講的" in out


def test_empty_history_returns_empty():
    assert social_dynamics_hint([], persona_name="小小") == ""
