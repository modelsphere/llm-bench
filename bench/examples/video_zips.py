"""Build self-contained video ZIPs from the illustrated examples or a local Phanmovie dataset."""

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


def write_samples(path, rows, images):
    with ZipFile(path, "x") as archive:
        archive.writestr("dataset.jsonl", "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))
        for name, image in images.items():
            if isinstance(image, Path):
                archive.write(image, f"images/{name}")
            else:
                with archive.open(f"images/{name}", "w") as out:
                    image.save(out, "PNG")


def main(directory: Path, phanmovie_dataset: Path | None = None):
    directory.mkdir(exist_ok=True, parents=True)
    frames = [{
        "prompt": "固定镜头，红色小球从画面左侧平稳滚向右侧，背景保持不变。",
        "first_frame": "images/first.png", "last_frame": "images/last.png",
    }]
    frame_images = {"first.png": scene(200), "last.png": scene(760)}
    references = [{
        "prompt": "固定镜头，Image1 中的红色小球在青绿色地面上轻轻弹跳，保持简洁的插画风格。",
        "reference_images": ["images/subject.png"], "background_image": "images/background.png",
    }]
    subjects = {"subject.png": scene(480).crop((320, 160, 640, 480)), "background.png": scene()}
    version = "v1"
    if phanmovie_dataset is not None:
        version = "v2"
        inputs = json.loads((phanmovie_dataset / "phanmovie.json").read_text(encoding="utf-8"))["inputs"]
        assets = phanmovie_dataset / "assets"
        frame_images["empty.png"] = scene()
        for name in ("first.jpg", "last.jpg", "reference.jpg"):
            frame_images[name] = assets / name
        for first, last, prompt in [
            ("last.png", "empty.png", "红球向上弹起，越过画面右缘离开镜头，地面上的影子随之消失。"),
            ("empty.png", "first.png", "A red ball drops into the frame, bounces twice and settles on the left."),
            ("first.jpg", "last.jpg", inputs["first_last"]["prompt"]),
            ("last.jpg", "reference.jpg", "镜头沿海边石巷升起，转向内陆，越过屋顶，露出云层下连绵的山丘。"),
            ("reference.jpg", "first.jpg", "Pull back from the hills through an open window to reveal a small vase on a white table."),
        ]:
            frames.append({"prompt": prompt, "first_frame": f"images/{first}", "last_frame": f"images/{last}"})

        # Use only the named stills, never audio or a path supplied by the manifest.
        prompts = {tuple(row["media"]): row["prompt"] for row in inputs["image"]}
        for name in ("02_wooden_boat.jpg", "03_laptop_coffee.jpg", "07_robot_arm.png", "09_cat_window.jpg"):
            source = Path("assets/wan2_2_i2v") / name
            subjects[name] = phanmovie_dataset / source
            references.append({"prompt": prompts[(source.as_posix(),)], "reference_images": [f"images/{name}"]})
        references.append({
            "prompt": "Image1 中的白猫跳上 Image2 中的书桌，在电脑旁坐下。咖啡杯留在原处，镜头保持固定。",
            "reference_images": ["images/09_cat_window.jpg", "images/03_laptop_coffee.jpg"],
        })
    write_samples(directory / f"first-last-{version}.zip", frames, frame_images)
    write_samples(directory / f"msr-{version}.zip", references, subjects)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--phanmovie-dataset", type=Path, help="Build the six-sample v2 sets from this directory.")
    args = parser.parse_args()
    main(args.directory, args.phanmovie_dataset)
