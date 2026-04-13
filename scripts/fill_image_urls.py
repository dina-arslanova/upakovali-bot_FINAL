"""Заполняет поле image_url в data/box_designs.json по маппингу дизайн → URL."""

import json
from pathlib import Path

DESIGN_IMAGE_MAP = {
    "bronze": "https://optim.tildacdn.com/stor6366-3464-4562-a462-366135356139/-/format/webp/a6485bdd884d524cf710117b9c614805.jpg.webp",
    "sweet_cherry": "https://optim.tildacdn.com/stor6538-3365-4734-b237-376335653663/-/format/webp/19168669.jpg.webp",
    "lavender": "https://optim.tildacdn.com/stor3335-3861-4631-a163-396633323239/-/format/webp/52418487.jpg.webp",
    "craft": "https://optim.tildacdn.com/stor3137-3866-4138-b631-646261303135/-/format/webp/dc7d840d740d97ee037cea6a612fb7fb.jpg.webp",
    "green_stars": "https://optim.tildacdn.com/stor3030-3133-4331-b634-386139303563/-/format/webp/20744f2d6e293509ba38fb5b74bbf215.jpg.webp",
    "blackberry": "https://optim.tildacdn.com/stor3266-3934-4435-b530-353136323130/-/format/webp/6e336269566ee21e02609ba52718074e.jpg.webp",
    "total_red": "https://optim.tildacdn.com/stor6264-6332-4436-a536-303734356565/-/format/webp/ea6eae7a93138394665b9826e376d156.jpg.webp",
    "grafit": "https://optim.tildacdn.com/stor3932-3132-4562-b230-353233333332/-/format/webp/9e164192bdc033b9e15cebaceb7c7e20.png.webp",
    "zelenii": "https://optim.tildacdn.com/stor3634-3735-4632-b466-636463613230/-/format/webp/df3d809b5b0ac937902cc189b60ebb5d.png.webp",
    "bora_bora_blue": "https://optim.tildacdn.com/stor3132-3630-4235-a361-623738613663/-/format/webp/30244995.png.webp",
    "grafito": "https://optim.tildacdn.com/stor3837-3736-4163-b063-636263363764/-/format/webp/54587079.jpg.webp",
    "lemon": "https://optim.tildacdn.com/stor3265-3631-4263-b064-396438636164/-/format/webp/94499636.jpg.webp",
}

def main() -> None:
    path = Path("data/box_designs.json")
    with open(path, encoding="utf-8") as f:
        designs = json.load(f)

    updated = 0
    missing = set()

    for entry in designs:
        design_name = entry["design"]
        url = DESIGN_IMAGE_MAP.get(design_name)
        if url:
            entry["image_url"] = url
            updated += 1
        else:
            missing.add(design_name)

    with open(path, "w", encoding="utf-8") as f:
        json.dump(designs, f, ensure_ascii=False, indent=2)

    empty = sum(1 for d in designs if not d.get("image_url"))
    print(f"Обновлено записей: {updated}")
    print(f"Пустых image_url осталось: {empty}")
    if missing:
        print(f"Дизайны без URL: {missing}")


if __name__ == "__main__":
    main()
