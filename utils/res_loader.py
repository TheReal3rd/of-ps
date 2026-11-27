import os
import json
from PIL import Image

res = {}
data_dir = "./resources/data"
img_dir = "./resources/swirlnoisetexture"


def convert_lists_to_tuples(obj):
    if isinstance(obj, list):
        return tuple(convert_lists_to_tuples(item) for item in obj)
    elif isinstance(obj, dict):
        return {key: convert_lists_to_tuples(value) for key, value in obj.items()}
    else:
        return obj


def init():
    global res
    for f in os.listdir(data_dir):
        with open(os.path.join(data_dir, f), "r", encoding="UTF-8") as jf:
            res[f.split(".")[0]] = json.load(jf)
    for f in os.listdir(img_dir):
        res[f] = Image.open(os.path.join(img_dir, f)).convert("RGBA")
    for key in res:
        res[key] = convert_lists_to_tuples(res[key])
    # Optional private-server wideners (safe no-ops when flags are off / modules absent).
    try:
        from config import Config

        if getattr(Config, "BLESS_TREE_EVERGREEN_ALL", False):
            from utils import wishing_tree

            wishing_tree.apply_evergreen_to_res()
        if getattr(Config, "ROTA_SHOP_EVERGREEN_ALL", False):
            from utils import rota_shop

            rota_shop.apply_evergreen_to_res()
        if getattr(Config, "MINIGAME_EVERGREEN_ALL", False):
            from utils import minigame_season

            minigame_season.apply_evergreen_to_res()
    except Exception:
        pass
