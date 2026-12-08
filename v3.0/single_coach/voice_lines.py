"""3.0 单人教练语音和字幕文字。修改引号内的话术，保留花括号中的字段名。"""

# 两种模式共用
COMMON = {
    "welcome": "欢迎来到模拟器。",
    "welcome_engineer": "单人教练已就绪。",
    "lap_time": "这一圈用时 {minutes} 分 {seconds:.1f} 秒。",
}

# 初级提醒
BEGINNER = {
    # 初0：点击开始
    "pit_start": "如果还在维修区菜单，请点击左上角的开始按钮。",
    # 初1、初2：踏板练习及确认
    "brake_name": "刹车",
    "throttle_name": "油门",
    "brake_intro": "我们先熟悉一下。先别挂挡，左脚踩一下刹车。",
    "throttle_intro": "现在熟悉油门。保持空挡，右脚轻踩一下油门。",
    "pedal_retry_first": "请先松开{pedal}，再轻踩一下。",
    "pedal_retry_second": "请松开{pedal}，再轻踩一次。",
    "pedal_confirmed_once": "对，{pedal}找到了。松开后，再踩一次。",
    "brake_complete": "很好，刹车练习完成。松开刹车，准备练习油门。",
    "throttle_complete": "很好，油门练习完成。请松开油门。",
    # 初3：挂挡及起步
    "shift_first": "现在是空挡，先挂一挡。",
    "shift_retry": "车还在空挡，请先挂一挡。",
    "drive_in_first": "一挡挂好了，慢慢松开刹车，轻轻给油。",
    "drive": "慢慢松开刹车，轻轻给油。",
    "drive_retry": "松开刹车，再轻轻踩一点油门。",
    "upshift": "升一挡。",
    "upshift_limit": "升一挡，转速接近上限了。",
    "downshift": "降一挡。",
    # 初4：起步、出维修区及导航线
    "moving": "很好，车动起来了，慢慢打方向上赛道。",
    "pit_exit": "第一圈先熟悉方向和刹车，慢一点也可以。",
    "pit_exit_engineer": "已驶出维修区。第一圈练习转向和制动。",
    "racing_line": "沿着地面的导航线行驶，看到红色区域提前刹车，慢慢熟悉。",
    # 初5、初6：过弯及刹车
    "turn_intro": "看到弯道，先松油减速，再转方向。",
    "turn_praise": "刚才这个弯顺利过来了，保持这个节奏。",
    "turn_accelerate": "方向回正了，可以慢慢加油。",
    "brake_preview": "前面要减速了，先松油，再轻踩刹车。",
    "brake_preview_engineer": "前方减速，松油后轻踩刹车。",
    # 初7：出界与回场
    "off_track": "出赛道了。先松油，稳住车。",
    "off_track_shift": "如果需要倒车，先确认后方安全，再挂 R 挡。",
    "off_track_reverse": "确认后方安全，轻踩油门，慢慢倒回赛道。",
    "back_on_track_reverse": "回到赛道了。先停稳，确认安全，再挂前进挡。",
    "back_on_track": "回来了，没关系。下个弯我们早一点减速。",
    "recovery_review": "接下来几个弯慢一点，先在直线上刹车，速度降下来再转方向。",
    # 初8、初9：计时开始及圈末反馈
    "timed_lap_start": "计时圈开始了，保持自己的节奏。",
    "first_lap_finish": "很好，第一圈完成了！{lap_feedback}保持这个节奏，下一圈我们只练进弯前减速。",
    "invalid_lap_finish": "这一圈跑完了，下一圈先保持车在赛道内。",
    "lap_finish": "{lap_feedback}下一圈继续练习进弯前减速。",
    # 初10：撞车安慰与脱困
    "collision_first": "没关系，我们慢慢来。先深吸一口气，回正方向盘。",
    "collision_repeat": "没事，再来一次就好。深吸一口气，回正方向盘。",
    "collision_shift": "确认后方安全，拨两下左边拨片，挂到 R 挡。",
    "collision_shift_any": "确认后方安全，挂到 R 挡。",
    "collision_reverse": "好，挂上了。我们轻轻给油，慢慢回到赛道。",
    # Keep reading old custom files that may still contain these keys.
    "collision_forward": "先停稳。确认前方有空间，再挂前进挡，慢慢回赛道。",
    "collision_recovered": "很好，回来了。我们先把节奏找回来，下一弯慢一点就好。",
    "collision_continue": "车已经稳住了，没关系。按自己的节奏继续就好。",
}

DEFAULT_PHRASES = COMMON | BEGINNER
UNUSED_COLLISION_PHRASES = {"collision_forward", "collision_recovered", "collision_continue"}
