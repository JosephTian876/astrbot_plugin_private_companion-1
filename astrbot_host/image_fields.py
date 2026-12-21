"""Parameter metadata shared by the SD WebUI editor and the offline search catalog."""

SD_WEBUI_FIELDS = {
    # Connection fields live on the backend itself, outside the request parameters.
    "sampler_name": {"kind": "text", "group": "sampling", "storage": "parameters", "label": "采样器"},
    "scheduler": {"kind": "text", "group": "sampling", "storage": "parameters", "label": "调度器"},
    "steps": {"kind": "integer", "group": "sampling", "storage": "parameters", "label": "采样步数",
              "default": 24, "min": 1, "max": 150},
    "cfg_scale": {"kind": "number", "group": "sampling", "storage": "parameters", "label": "CFG",
                  "default": 7, "min": 0, "max": 30, "step": 0.1},
    "distilled_cfg_scale": {"kind": "number", "group": "sampling", "storage": "parameters",
                            "label": "Distilled CFG（Flux / Forge）",
                            "min": 0, "max": 30, "step": 0.1},
    "width": {"kind": "integer", "group": "sampling", "storage": "parameters", "label": "宽度",
              "default": 768, "min": 64, "max": 8192, "step": 64},
    "height": {"kind": "integer", "group": "sampling", "storage": "parameters", "label": "高度",
               "default": 768, "min": 64, "max": 8192, "step": 64},
    "aspect_ratio": {"kind": "select", "group": "sampling", "storage": "parameters", "label": "画布宽高比",
                     "help": "任务没有指定宽高时，按所选比例和画布面积换算尺寸。"},
    "override_settings.sd_model_checkpoint": {"kind": "text", "group": "override", "storage": "parameters",
                                              "label": "指定底模", "maxlength": 240},
    "override_settings.sd_vae": {"kind": "text", "group": "override", "storage": "parameters",
                                 "label": "VAE 模型", "maxlength": 240},
    "override_settings.CLIP_stop_at_last_layers": {"kind": "integer", "group": "override", "storage": "parameters",
                                                  "label": "CLIP 跳过层数", "min": 1, "max": 12},
    "batch_size": {"kind": "integer", "group": "sampling", "storage": "parameters", "label": "批量数量",
                   "default": 1, "min": 1, "max": 4},
    "seed": {"kind": "integer", "group": "sampling", "storage": "parameters", "label": "随机种子",
             "default": -1, "min": -1, "max": 4294967295},
    "denoising_strength": {"kind": "number", "group": "sampling", "storage": "parameters", "label": "重绘幅度",
                           "default": 0.65, "min": 0, "max": 1, "step": 0.01},
    "enable_hr": {"kind": "boolean", "group": "hires", "storage": "parameters", "label": "开启 Hires.fix 高清修复",
                  "default": False},
    "hr_scale": {"kind": "number", "group": "hires", "storage": "parameters", "label": "高清放大倍率",
                 "default": 1.5, "min": 1, "max": 4, "step": 0.1},
    "hr_upscaler": {"kind": "text", "group": "hires", "storage": "parameters", "label": "高清放大算法"},
    "hr_second_pass_steps": {"kind": "integer", "group": "hires", "storage": "parameters", "label": "高清重绘步数",
                             "default": 0, "min": 0, "max": 150},
    "hr_denoising_strength": {"kind": "number", "group": "hires", "storage": "parameters", "label": "高清重绘幅度",
                              "default": 0.45, "min": 0, "max": 1, "step": 0.01},
    "mask_blur": {"kind": "integer", "group": "inpaint", "storage": "parameters", "label": "蒙版羽化像素",
                  "default": 4, "min": 0, "max": 64},
    "inpaint_full_res": {"kind": "boolean", "group": "inpaint", "storage": "parameters", "label": "仅蒙版区域高分重绘",
                         "default": True},
    "inpaint_full_res_padding": {"kind": "integer", "group": "inpaint", "storage": "parameters", "label": "蒙版周边留白像素",
                                 "default": 32, "min": 0, "max": 256},
    "adetailer_enabled": {"kind": "boolean", "group": "extensions", "storage": "parameters", "label": "启用 ADetailer 人脸精修",
                          "default": False},
    "ip_adapter_enabled": {"kind": "boolean", "group": "extensions", "storage": "parameters", "label": "启用 IP-Adapter 参考一致性",
                           "default": False},
    "inpainting_fill": {"kind": "integer", "group": "inpaint", "storage": "parameters", "label": "蒙版填充方式",
                        "default": 1, "min": 0, "max": 3, "help": "0 填充，1 原图，2 潜空间噪声，3 潜空间空白"},
    "inpainting_mask_invert": {"kind": "integer", "group": "inpaint", "storage": "parameters", "label": "反转重绘蒙版",
                               "default": 0, "min": 0, "max": 1, "help": "0 重绘蒙版内，1 重绘蒙版外"},
    "resize_mode": {"kind": "integer", "group": "inpaint", "storage": "parameters", "label": "改图缩放方式",
                    "min": 0, "max": 3, "help": "未指定时普通改图沿用服务端设置，蒙版改图使用 0。"},
    "adetailer_model": {"kind": "text", "group": "extensions", "storage": "parameters", "label": "ADetailer 人脸精修模型",
                        "default": "face_yolov8n.pt"},
    "ip_adapter_model": {"kind": "text", "group": "extensions", "storage": "parameters", "label": "IP-Adapter 参考模型"},
    "ip_adapter_weight": {"kind": "number", "group": "extensions", "storage": "parameters", "label": "IP-Adapter 参考权重",
                          "default": 0.7, "min": 0, "max": 2, "step": 0.01},
}

# Masked and ordinary edits share the same saved overrides. Generation strips
# denoising, masking and reference-image parameters before sending the request.
for _name, _spec in SD_WEBUI_FIELDS.items():
    if _spec["group"] == "inpaint" or _name == "denoising_strength" or _name.startswith("ip_adapter_"):
        _spec["operations"] = ["edit"]
    else:
        _spec["operations"] = ["generate", "edit"]
    if _name.startswith("hr_"):
        _spec["requires"] = "enable_hr"
    elif _name == "adetailer_model":
        _spec["requires"] = "adetailer_enabled"
    elif _name in {"ip_adapter_model", "ip_adapter_weight"}:
        _spec["requires"] = "ip_adapter_enabled"
