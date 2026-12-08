"""进阶教练的语音和建议话术。"""
ACTIONS = {
    "review": "先看进弯到出弯的操作。",
    "earlier_brake": "试着稍早开始刹车，留出时间松刹再转向。",
    "earlier_throttle": "试着更早平顺恢复油门，保持出弯线路。",
    "keep_exit": "保持这次的出弯操作。",
}


def advice_text(action, corner_id):
    return ACTIONS.get(action, ACTIONS["review"])


def review_line(corner_id):
    return f"第 {corner_id} 弯这几圈都在丢时间。方便时回维修区，看一下第 {corner_id} 弯的对比。"


def approach_line(corner_id, action):
    short = {
        "review": "留意进弯到出弯的操作。",
        "earlier_brake": "稍早一点开始刹车。",
        "earlier_throttle": "出弯时稍早平顺给油。",
        "keep_exit": "保持出弯操作。",
    }
    return f"前面是第 {corner_id} 弯，{short.get(action, short['review'])}"

