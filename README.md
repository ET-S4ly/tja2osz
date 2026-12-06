# tja2osz

把含 TJA 谱面和音频的 ZIP 批量转换为可导入 osu!taiko 的 OSZ。同一首歌的多个难度放进一个 OSZ，分类 ZIP 内的多首歌分别打包。

Convert TJA chart ZIPs into osu!taiko beatmap sets. Supports batch conversion, multiple difficulties per song and optional backgrounds.

## 快速开始 / Quick start

需要 Python 3.10 或更新版本。在项目目录运行以下命令。将 `./charts` 换成自己的 ZIP 文件或曲包目录。

Requires Python 3.10 or later. From the project directory, install the converter and pass in a ZIP file or a directory of ZIPs.

```sh
python -m pip install ".[full]"
tja2osz ./charts --recursive --output ./osz_output
```

`.[full]` 包含日文罗马化和大图缩放所需的依赖。只需要基本转换时，可以运行 `python -m pip install .`，或在源码目录运行 `python -X utf8 -m tja2osz ./charts --recursive`。基本转换可离线运行。

Windows 用户也可以双击 `convert.cmd` 输入路径，或将 ZIP、曲包文件夹拖到它上面。直接回车会扫描脚本所在目录。安装后的 `tja2osz` 命令默认使用当前目录。

默认输出至输入目录下的 `osz_output`。转换完成后，将生成的 `.osz` 拖入 osu!。对于整套谱面，传入存放 ZIP 的上级目录并加上 `--recursive`。已有同名输出会跳过，使用 `--overwrite` 可替换。

### 输入 ZIP

包内可按歌曲分子目录，TJA 的 `WAVE` 指向对应音频。音频支持 Ogg Vorbis 和 MP3，转换时原样写入 OSZ。

```text
example.zip
├── song-a/
│   ├── chart.tja
│   └── music.ogg
└── song-b/
    ├── chart.tja
    └── music.mp3
```

## 转换规则

| TJA 难度 | osu!taiko 难度 | OD |
| --- | --- | ---: |
| 梅 / Easy / 0 | Kantan | 5 |
| 竹 / Normal / 1 | Futsuu | 6 |
| 松 / Hard / 2 | Muzukashii | 7 |
| 魔王 / Oni / 3 | Oni | 8 |
| 里魔王 / Edit / 4 | Inner Oni | 8 |

所有难度的 HP 为 5，基础滚速为 1。默认统一滚速倍率，`--keep-scroll` 可保留 osu! 能表达的局部滚速变化。

- 时间轴按 TJA 的 `OFFSET`、BPM、小节拍号和 `#DELAY` 换算。正的 TJA `OFFSET` 使谱面相对音频提前。时间用分数累计，写入 osu! 时取整到毫秒。手动校准用 `--offset-ms`，正值使音符整体更晚。
- 咚、咔和大音符保留击打类型。连打映射为鼓卷，气球和久寿玉映射为转盘，保留长音的起止时间。击数和计分按 osu!taiko 的规则计算，原谱 `BALLOON` 数值写入 `.osu` 注释供对照。
- 分岔谱默认选 Master，可通过 `--branch normal` 或 `--branch expert` 更换。每个难度依次优先选单人谱、P1、P2。Go-Go 段映射为 Kiai。
- 原曲名和曲师名保存在 Unicode 字段。罗马化字段优先采用 `TITLEEN` 和 `ARTISTEN`，其余日文由 pykakasi 转写。遇到无可用读音的文字时保留原文。
- `--encoding cp932` 或 `--encoding gb18030` 可手动指定 TJA 编码。`--recover` 可兼容部分旧谱的长音标记、结尾和音频文件名。

## 曲绘

默认采用 ZIP 中由 `BGIMAGE` 指定的曲绘，也可在待转换目录的 `backgrounds` 文件夹放入 JPG、JPEG 或 PNG，为缺图的谱面配图。可用以下命令显式指定图库并按文件名中的数字顺序分配，图库用完后从第一张继续。

```sh
tja2osz ./charts --recursive --background-dir ./backgrounds --cycle-backgrounds
```

`--background-start 5` 从图库第 5 张开始。同一首歌的各难度共用一张图。图片旁有同名 UTF-8 `.txt` 时，署名说明会打进 OSZ。超过 16 MiB 的本地图可用 Pillow 等比缩小包内副本。

`--commons-category` 接收 Wikimedia Commons 分类名或分类链接，按分类顺序获取支持的授权图片，并把作者、作品来源和授权写进 `background-credit.txt`。此模式需要网络。

## 开发

```sh
python -m pip install ".[full]"
python -X utf8 -B -m unittest discover -s tests -v
```

测试用例在运行时创建输入 ZIP，覆盖节拍、偏移、长音、分岔、文件编码、曲绘和批量打包。转换依据见 [osu! 谱面格式](https://osu.ppy.sh/wiki/en/Client/File_formats/osu_(file_format)) 和 [osu!taiko 谱面转换器](https://github.com/ppy/osu/blob/master/osu.Game.Rulesets.Taiko/Beatmaps/TaikoBeatmapConverter.cs)。

项目包含转换器、文档和测试代码，采用 [MIT 许可证](LICENSE)。实际转换所用的谱面、音频和曲绘由使用者提供。
