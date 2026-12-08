"""独立公司品牌及关于信息，修改下方文字即可。"""
import tkinter as tk
from tkinter import messagebox, ttk

BRAND_NAME = "Racing Coach"
PRODUCT_NAME = "本地赛车语音教练"
GAME_NAME = "Assetto Corsa"
POWERED_BY = "POWERED BY"
COPYRIGHT = "Copyright 2026 Racing Coach contributors"
PRODUCT_VERSION = "Version 3.0 · Local Racing Voice Coach"


def create_brand_button(parent, *, version):
    """返回首页按钮。宿主传入其当前构建标识。"""
    style = ttk.Style(parent)
    style.configure("Brand.TButton", font=("Segoe UI", 13, "bold"), foreground="#16324d",
                    background="#f2f5f8", borderwidth=0, padding=(6, 2))
    style.map("Brand.TButton", background=[("active", "#e4edf4")])
    style.configure("BrandCaption.TLabel", font=("Segoe UI", 8), foreground="#788692",
                    background="#f2f5f8")

    def show_about():
        messagebox.showinfo(
            f"关于 {BRAND_NAME}",
            f"{PRODUCT_NAME}\n适用游戏  {GAME_NAME}\n\n{COPYRIGHT}\n{PRODUCT_VERSION}",
            parent=parent.winfo_toplevel(),
        )

    area = ttk.Frame(parent)
    ttk.Label(area, text=POWERED_BY, style="BrandCaption.TLabel").pack(anchor="center")
    ttk.Button(area, text=BRAND_NAME, style="Brand.TButton",
               cursor="hand2", command=show_about).pack(anchor="center")
    return area
