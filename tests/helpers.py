from __future__ import annotations

import json

from investment_agent.providers.types import ModelResponse


class SupportingJudge:
    """Test double for the semantic check: labels every claim the same way.

    Subclasses provide provider_name, model_name, deployment, and serving_engine.
    """

    label = "supported"

    def complete(self, *, system_instruction, prompt, max_tokens) -> ModelResponse:
        del system_instruction, max_tokens
        items = json.loads(prompt.split("\n", 1)[1])
        return ModelResponse(
            provider=self.provider_name,
            model=self.model_name,
            deployment=self.deployment,
            serving_engine=self.serving_engine,
            content=json.dumps(
                [
                    {"id": item["id"], "label": self.label, "reason": "test"}
                    for item in items
                ]
            ),
            prompt_tokens=30,
            completion_tokens=10,
            estimated_cost_usd=0.001,
        )


def write_minimal_text_pdf(path, text: str) -> None:
    escaped_text = (
        text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    )
    content = f"BT\n/F1 18 Tf\n72 720 Td\n({escaped_text}) Tj\nET\n"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>"
        ),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        (
            f"<< /Length {len(content.encode('ascii'))} >>\nstream\n"
            f"{content}endstream"
        ).encode("ascii"),
    ]

    payload = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, body in enumerate(objects, start=1):
        offsets.append(len(payload))
        payload.extend(f"{index} 0 obj\n".encode("ascii"))
        payload.extend(body)
        payload.extend(b"\nendobj\n")

    xref_offset = len(payload)
    payload.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    payload.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        payload.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    payload.extend(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_offset}\n%%EOF\n"
        ).encode("ascii")
    )
    path.write_bytes(bytes(payload))
