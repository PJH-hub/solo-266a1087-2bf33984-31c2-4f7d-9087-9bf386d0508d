#!/usr/bin/env python3
"""生成一组演示用 64×64 水深 CSV。

用法：python3 scripts/gen_sample.py [输出目录]

生成 3 个瓦片的 CSV（对应应交范围 3×3 中的 (0,0)、(0,1)、(1,0)）：
  * (0,0)：一个内部小洞 + 贴右边界的半片洞（与 (0,1) 连成跨瓦片缺测片）
  * (0,1)：贴左边界的半片洞 + 贴底边界的洞（碰到应交未交的 (1,1)，标“待核”）
  * (1,0)：无缺的整片
录入应交瓦片 (0,0)~(2,2) 后依次交图，即可在清单页看到合并与状态变化。
"""
import csv
import os
import sys

SIZE = 64


def write_tile(path, missing):
    with open(path, "w", newline="") as f:
        writer = csv.writer(f)
        for r in range(SIZE):
            writer.writerow(["" if (r, c) in missing else "12.5" for c in range(SIZE)])


def main():
    out = sys.argv[1] if len(sys.argv) > 1 else "sample_data"
    os.makedirs(out, exist_ok=True)

    missing_00 = {(r, c) for r in range(10, 14) for c in range(10, 14)}  # 内部 4×4 洞
    missing_00 |= {(r, c) for r in range(30, 40) for c in range(60, 64)}  # 贴右边界
    write_tile(os.path.join(out, "tile_0_0.csv"), missing_00)

    missing_01 = {(r, c) for r in range(30, 40) for c in range(0, 4)}  # 贴左边界，与 (0,0) 连片
    missing_01 |= {(r, c) for r in range(60, 64) for c in range(20, 26)}  # 贴底边界，邻 (1,1) 未交
    write_tile(os.path.join(out, "tile_0_1.csv"), missing_01)

    write_tile(os.path.join(out, "tile_1_0.csv"), set())  # 整片无缺测

    print(f"已生成演示 CSV 到 {out}/：tile_0_0.csv, tile_0_1.csv, tile_1_0.csv")
    print("在“应交瓦片”页录入 (0,0)~(2,2) 共 9 片后，按坐标依次交图即可看到效果。")


if __name__ == "__main__":
    main()
