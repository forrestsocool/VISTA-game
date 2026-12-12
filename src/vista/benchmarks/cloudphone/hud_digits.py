"""7x9 binary digit prototypes for the two 720p numeric HUD fonts.

Each row is a digit (0 through 9). Samples are tightly cropped by column,
box resampled and packed in row-major order. Zero marks a narrow numeral 1.
Multiple prototypes cover compression and horizontal subpixel differences.
"""

M2_DIGITS = (
    (0x3ec50e1c1870f13e, 0x3ec7060c183071be, 0x3ec78e0c1838d19c,),  # 0
    (0x0,),  # 1
    (0x3ec70c18638c307e, 0x3cc40c10638c1066,),  # 2
    (0x3ec60c10e06071be,),  # 3
    (0x61c78b36cdfc302,),  # 4
    (0x3ec18377702071be,),  # 5
    (0x1ec58367fc38f19e, 0x3e418367fc7871be,),  # 6
    (0x7f060820c3060c10,),  # 7
    (0x3ec70df3e87061be, 0x3ec78d13e83060be, 0x3ec50f13e87061ba,),  # 8
    (0x3ec5060e37a051be, 0x3ec7870e33e071be, 0x3ec50e1e7760d13e, 0x3ec7061e3360512c,),  # 9
)

M3_DIGITS = (
    (0x1c658f0e1838510c, 0x1c4d8e0c1830d114, 0x3e458b1e3c78913e, 0x1e66870e1428499e, 0x1e658f0e1c38db1e,),  # 0
    (0x0, 0xfff1c3870e1c387,),  # 1
    (0x3c850c10618c107e, 0x3cc58c106186187f, 0x3ec704182086107f, 0x3c8504104082106a, 0x3ec70c10618e307f,),  # 2
    (0x3e860c31e06061fe, 0x3ccc0820c040e13c,),  # 3
    (0xe1c38b264ddc306, 0x61c68922c5fc102,),  # 4
    (0x3fc103f4302060be, 0x7e8103e4206041bc, 0x7ec183e66040f33c, 0x7fc183f6303071be, 0x3e4083f66060d1be,),  # 5
    (0x3e4483f62c78d13e, 0x3e6786f63c70f3be,),  # 6
    (0x7f06182081020810, 0x7f020c3041860830, 0x7f06182041061820,),  # 7
    (0x3e448913e458d13e, 0x1e478db1e478f1be, 0x3ccd0923c850e13c, 0x1e468db1c458519e, 0x3c458931c450612c, 0x3ccd89b3ecd0f1be, 0x3ec70413c8306082,),  # 8
    (0x1c458f0a33a0511e, 0x3cc50e1e7720f13c, 0x3e458f1a77e0913e,),  # 9
)
