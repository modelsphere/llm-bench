"""Build two small, self-contained video generation test inputs in a new directory."""

import argparse
import json
from pathlib import Path
from zipfile import ZipFile

from PIL import Image, ImageDraw


def scene(ball_x=None):
    image = Image.new("RGB", (960, 540), "#8ac8ef")
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 360, 960, 540), fill="#32848a")
    if ball_x is not None:
        draw.ellipse((ball_x - 91, 397, ball_x + 121, 431), fill="#24656f")
        draw.ellipse((ball_x - 100, 218, ball_x + 100, 418), fill="#df2619")
        draw.ellipse((ball_x - 62, 251, ball_x - 28, 277), fill="#ffb198")
    return image


def write_sample(path, row, images):
    with ZipFile(path, "x") as archive:
        archive.writestr("dataset.jsonl", json.dumps(row, ensure_ascii=False) + "\n")
        for name, image in images.items():
            with archive.open(f"images/{name}.png", "w") as out:
                image.save(out, "PNG")


def main(directory: Path):
    directory.mkdir(exist_ok=True, parents=True)
    write_sample(directory / "first-last-v1.zip", {
        "prompt": "固定镜头，红色小球从画面左侧平稳滚向右侧，背景保持不变。",
        "first_frame": "images/first.png", "last_frame": "images/last.png",
    }, {"first": scene(200), "last": scene(760)})
    write_sample(directory / "msr-v1.zip", {
        "prompt": "固定镜头，Image1 中的红色小球在青绿色地面上轻轻弹跳，保持简洁的插画风格。",
        "reference_images": ["images/subject.png"], "background_image": "images/background.png",
    }, {"subject": scene(480).crop((320, 160, 640, 480)), "background": scene()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    main(parser.parse_args().directory)
