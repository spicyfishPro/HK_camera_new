"""由拍摄人明确输入的本机材料，没有挂牌、种植表或田间行身份。"""
from __future__ import annotations

from dataclasses import dataclass
import unicodedata

from .field_tag_lookup import validate_windows_filename_segment


def material_text(value: str) -> str:
    """让复制、输入法和不同文件系统产生的等价字符使用同一名称。"""
    return unicodedata.normalize("NFC", value.strip())


def _name(value: str, label: str) -> str:
    value = material_text(value)
    if not value:
        raise ValueError(f"请输入{label}")
    return validate_windows_filename_segment(value, label=label)


@dataclass(frozen=True)
class CustomMaterial:
    population_name: str
    accession_no: str
    photographer_id: int
    photographer_name: str

    def __post_init__(self):
        object.__setattr__(self, "population_name", _name(self.population_name, "群体名称"))
        object.__setattr__(self, "accession_no", _name(self.accession_no, "材料名称或编号"))
        if (type(self.photographer_id) is not int or self.photographer_id <= 0
                or not self.photographer_name.strip()):
            raise ValueError("请先登记拍摄人")

    @property
    def photographer(self):
        return {"id": self.photographer_id, "display_name": self.photographer_name}

    def snapshot(self):
        return {
            "source_reference": {"kind": "custom"},
            "population_name": self.population_name,
            "accession_no": self.accession_no,
            "photographer": self.photographer,
        }
