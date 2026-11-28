"""Pydantic 请求/响应模型与输入校验。所有长度数值均为 0.1mm 整数单位。"""
from __future__ import annotations

from pydantic import BaseModel, Field, StrictInt, field_validator

from .solver import MAX_DOTS_PER_SIDE, MAX_OFFSETS_PER_AXIS, MAX_SHEETS

# StrictInt 拒绝 bool/float 伪装成整数（Pydantic 默认会把 True  coerce 成 1）
Point = tuple[StrictInt, StrictInt]


class SheetPayload(BaseModel):
    front: list[Point] = Field(default_factory=list, description="正面点 [[x,y], ...]")
    back: list[Point] = Field(default_factory=list, description="背面点（背面自身坐标）")


class ManuscriptUpload(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    width: StrictInt = Field(gt=0, description="纸张宽，0.1mm 整数单位")
    height: StrictInt = Field(gt=0, description="纸张高，0.1mm 整数单位")
    sheets: list[SheetPayload]

    @field_validator("sheets")
    @classmethod
    def _check_sheets(cls, v: list[SheetPayload]) -> list[SheetPayload]:
        if not 1 <= len(v) <= MAX_SHEETS:
            raise ValueError(f"同批次张数必须在 1..{MAX_SHEETS} 之间")
        for i, s in enumerate(v):
            if len(s.front) > MAX_DOTS_PER_SIDE or len(s.back) > MAX_DOTS_PER_SIDE:
                raise ValueError(f"第 {i + 1} 张每面点数不得超过 {MAX_DOTS_PER_SIDE}")
            for label, pts in (("正面", s.front), ("背面", s.back)):
                for x, y in pts:
                    if x < 0 or y < 0:
                        raise ValueError(f"第 {i + 1} 张{label}存在负坐标")
                if len(set(pts)) != len(pts):
                    raise ValueError(f"第 {i + 1} 张{label}存在重复点")
        return v

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("name 不能为空")
        return v


class CalibrationPayload(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    offsets_x: list[StrictInt] = Field(description="x 轴整数偏移候选，至多 41 个")
    offsets_y: list[StrictInt] = Field(description="y 轴整数偏移候选，至多 41 个")
    error_lo_x: StrictInt
    error_hi_x: StrictInt
    error_lo_y: StrictInt
    error_hi_y: StrictInt

    @field_validator("offsets_x", "offsets_y")
    @classmethod
    def _check_offsets(cls, v: list[int]) -> list[int]:
        if not v:
            raise ValueError("偏移列表不能为空")
        if len(v) > MAX_OFFSETS_PER_AXIS:
            raise ValueError(f"每轴偏移至多 {MAX_OFFSETS_PER_AXIS} 个")
        return v

    def validate_ranges(self) -> None:
        if self.error_lo_x > self.error_hi_x or self.error_lo_y > self.error_hi_y:
            raise ValueError("连续误差范围下界不得大于上界")


class JobCreate(BaseModel):
    manuscript_id: StrictInt = Field(gt=0)
    calibration_id: StrictInt = Field(gt=0)
    min_distance: StrictInt = Field(ge=0, description="最小点距，0.1mm 整数单位")
    compute_delay_ms: StrictInt = Field(
        default=0, ge=0, le=10000,
        description="测试用：计算前延时，便于演示计算期间更换校准",
    )


class ViolationOut(BaseModel):
    sheet_index: int
    back_index: int
    front_index: int
    min_distance: int
    required: int


# ---------------- 印后流程 ----------------

class PrintRunCreate(BaseModel):
    job_id: StrictInt = Field(gt=0, description="有可行排版结果的排版任务号")
    quantity: StrictInt = Field(
        ge=1, le=100_000, description="本次登记印量（册），上限 10 万"
    )


class BoxClaimCreate(BaseModel):
    box_size: StrictInt = Field(description="箱型：只支持 5 / 10 / 20 册")


class ScrapCreate(BaseModel):
    sheet_lo: StrictInt = Field(ge=1, description="报废纸张流水号下界（含）")
    sheet_hi: StrictInt = Field(ge=1, description="报废纸张流水号上界（含）")


class JobResultOut(BaseModel):
    feasible: bool
    translation: tuple[int, int] | None
    calibration_id: int
    calibration_version: int
    width: int
    height: int
    min_distance: int
    candidate_count: int
    inbound_candidate_count: int
    # 正面坐标下的双面名义点位（每面含 front / back_flipped / back_nominal）
    sheets: list[dict]
    reason: str | None = None
    best_candidate: tuple[int, int] | None = None
    best_violation_count: int | None = None
    sample_violations: list[ViolationOut] = Field(default_factory=list)
