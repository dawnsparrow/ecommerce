"""ComfyUI 调用层：套用 COMFYUI_WORKFLOW_DIR 里的电商工作流出图。

两个工作流结构相同：节点 4 是 TextEncodeQwenImage21（提示词、参考图），节点 6 是 KSampler，
节点 8 是 SaveImage；文生图多一个节点 5（EmptyLatentImage，决定尺寸）。
图像编辑时，参考图经 LoadImage 接到节点 4 的 images.image_N 槽位。
"""
from __future__ import annotations

import json
import random
import time
import uuid
from pathlib import Path

import httpx

from app.config import DATA_DIR, get_settings, project_path

EDIT_WORKFLOW = "qwen21-ecommerce-edit-base25.json"
T2I_WORKFLOW = "qwen21-ecommerce-t2i-base25.json"
ENCODE_NODE, LATENT_NODE, SAMPLER_NODE, SAVE_NODE = "4", "5", "6", "8"


class ComfyError(Exception):
    pass


class ComfyUI:
    def __init__(self, base_url: str | None = None, workflow_dir: str | None = None):
        s = get_settings()
        self.workflow_dir = project_path(workflow_dir or s.comfyui_workflow_dir)
        self._http = httpx.Client(base_url=(base_url or s.comfyui_base_url).rstrip("/"), timeout=60)

    def is_up(self) -> bool:
        try:
            return self._http.get("/system_stats", timeout=5).status_code == 200
        except httpx.HTTPError:
            return False

    def _load(self, name: str) -> dict:
        path = self.workflow_dir / name
        if not path.exists():
            raise ComfyError(f"找不到工作流文件：{path}")
        return json.loads(path.read_text(encoding="utf-8"))

    def _upload(self, path: Path) -> str:
        with path.open("rb") as fh:
            resp = self._http.post(
                "/upload/image",
                files={"image": (f"ecm_{uuid.uuid4().hex[:8]}_{path.name}", fh)},
                data={"overwrite": "true"},
            )
        if resp.status_code != 200:
            raise ComfyError(f"上传参考图失败：{resp.status_code} {resp.text[:200]}")
        info = resp.json()
        return f"{info['subfolder']}/{info['name']}" if info.get("subfolder") else info["name"]

    def _run(self, workflow: dict, out_dir: Path, timeout: float) -> list[Path]:
        resp = self._http.post("/prompt", json={"prompt": workflow, "client_id": uuid.uuid4().hex})
        if resp.status_code != 200:
            raise ComfyError(f"提交工作流失败：{resp.status_code} {resp.text[:500]}")
        prompt_id = resp.json()["prompt_id"]
        deadline = time.time() + timeout
        while time.time() < deadline:
            history = self._http.get(f"/history/{prompt_id}").json().get(prompt_id)
            if history:
                status = history.get("status", {})
                if status.get("status_str") == "error":
                    raise ComfyError(f"工作流执行出错：{json.dumps(status.get('messages'), ensure_ascii=False)[:600]}")
                if status.get("completed") or history.get("outputs"):
                    return self._download(history.get("outputs", {}), out_dir)
            time.sleep(2)
        raise ComfyError(f"工作流超时（{timeout:.0f} 秒），prompt_id={prompt_id}")

    def _download(self, outputs: dict, out_dir: Path) -> list[Path]:
        out_dir.mkdir(parents=True, exist_ok=True)
        saved = []
        for node_output in outputs.values():
            for image in node_output.get("images", []):
                resp = self._http.get("/view", params={k: image.get(k, "") for k in ("filename", "subfolder", "type")})
                if resp.status_code != 200:
                    raise ComfyError(f"下载结果图失败：{resp.status_code}")
                target = out_dir / f"{uuid.uuid4().hex[:8]}_{image['filename']}"
                target.write_bytes(resp.content)
                saved.append(target)
        if not saved:
            raise ComfyError("工作流执行完成但没有输出图片")
        return saved

    def edit_image(
        self,
        prompt: str,
        image_paths: list[str | Path],
        *,
        resolution: int = 1024,
        negative_prompt: str = "",
        seed: int | None = None,
        out_dir: Path | None = None,
        timeout: float = 900,
    ) -> list[Path]:
        """按指令修改图片（换背景、去文字、加卖点等）。image_paths 最多 12 张参考图。"""
        if not image_paths:
            raise ComfyError("图像编辑至少需要一张参考图")
        wf = self._load(EDIT_WORKFLOW)
        encode = wf[ENCODE_NODE]["inputs"]
        encode.update(prompt=prompt, negative_prompt=negative_prompt, resolution=resolution)
        for index, path in enumerate(image_paths[:12], start=1):
            node_id = str(900 + index)
            wf[node_id] = {"class_type": "LoadImage", "inputs": {"image": self._upload(Path(path))}}
            encode[f"images.image_{index}"] = [node_id, 0]
        wf[SAMPLER_NODE]["inputs"]["seed"] = seed if seed is not None else random.randrange(2**31)
        return self._run(wf, out_dir or DATA_DIR / "images", timeout)

    def text_to_image(
        self,
        prompt: str,
        *,
        width: int = 1024,
        height: int = 1024,
        negative_prompt: str = "",
        seed: int | None = None,
        out_dir: Path | None = None,
        timeout: float = 900,
    ) -> list[Path]:
        wf = self._load(T2I_WORKFLOW)
        wf[ENCODE_NODE]["inputs"].update(prompt=prompt, negative_prompt=negative_prompt)
        wf[LATENT_NODE]["inputs"].update(width=width, height=height)
        wf[SAMPLER_NODE]["inputs"]["seed"] = seed if seed is not None else random.randrange(2**31)
        return self._run(wf, out_dir or DATA_DIR / "images", timeout)
