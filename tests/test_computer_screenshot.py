"""Desktop screenshots travel through the shared tool-media path."""

import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from agent_core import (
    Agent,
    ComputerScreenshotTool,
    ImagePart,
    LLMResponse,
    ProviderCapabilities,
    Session,
    ToolCall,
    ToolCatalog,
    ToolExecutionContext,
    ToolRuntimeServices,
    Workspace,
)
from agent_core.config import ContextCompressionConfig
from agent_core.tools.context import DesktopResult
from tests.agent_fixtures import AGENT_CONFIG, CONSOLIDATOR_PROMPT, MockProvider
from tests.image_fixtures import png_bytes


class ComputerScreenshotToolTest(unittest.TestCase):
    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.root = Path(self._directory.name)
        self.workspace = Workspace(self.root)
        self.session = Session()

    def context(self, capture, *, vision=True, vision_provider=None):
        return ToolExecutionContext(ToolRuntimeServices(
            workspace=self.workspace,
            session=self.session,
            input_modalities=frozenset({"text", "image"}) if vision else frozenset({"text"}),
            vision_provider=vision_provider,
            screenshot=capture,
        ))

    def capture(self, _arguments) -> DesktopResult:
        path = self.root / ".nosis" / "attachments" / "desktop.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(png_bytes(40, 20))
        return DesktopResult(screenshot=path)

    def test_returns_a_workspace_relative_image_attachment(self) -> None:
        result = ComputerScreenshotTool().execute(
            {"label": "desktop"}, self.context(self.capture)
        )

        self.assertEqual(
            result.attachments,
            (
                ImagePart(
                    path=".nosis/attachments/desktop.png",
                    mime_type="image/png",
                    filename="desktop.png",
                    size_bytes=(
                        self.root / ".nosis" / "attachments" / "desktop.png"
                    ).stat().st_size,
                ),
            ),
        )
        self.assertEqual(result.output["width"], 40)
        self.assertEqual(result.output["height"], 20)

    def test_is_available_only_for_direct_model_vision(self) -> None:
        tool = ComputerScreenshotTool()
        self.assertTrue(tool.available(self.context(self.capture).facts))
        self.assertFalse(tool.available(self.context(self.capture, vision=False, vision_provider=object()).facts))
        self.assertFalse(tool.available(self.context(None, vision=False).facts))

    def test_rejects_a_capture_outside_the_workspace(self) -> None:
        outside = Path(self.enterContext(tempfile.TemporaryDirectory())) / "outside.png"
        outside.write_bytes(png_bytes(4, 4))

        with self.assertRaisesRegex(ValueError, "not readable"):
            ComputerScreenshotTool().execute(
                {}, self.context(lambda _arguments: DesktopResult(screenshot=outside))
            )


class ComputerScreenshotContextTest(unittest.TestCase):
    def test_screenshot_reaches_the_next_model_request(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = Workspace(root)
            screenshot = root / ".nosis" / "attachments" / "desktop.png"
            screenshot.parent.mkdir(parents=True)
            screenshot.write_bytes(png_bytes(16, 10))
            session = Session()
            provider = MockProvider(
                [
                    LLMResponse(content=None, tool_calls=(
                        ToolCall("capture-1", "computer_screenshot", {"label": "desktop"}),
                    )),
                    "I can see the desktop.",
                ],
                input_tokens=10,
                max_context_tokens=100_000,
                capabilities=ProviderCapabilities(frozenset({"text", "image"})),
            )
            context = ToolExecutionContext(ToolRuntimeServices(
                workspace=workspace,
                session=session,
                input_modalities=frozenset({"text", "image"}),
                screenshot=lambda _arguments: DesktopResult(screenshot=screenshot),
            ))
            agent = Agent(
                provider=provider,
                system_prompt="S",
                consolidator_prompt=CONSOLIDATOR_PROMPT,
                config=replace(AGENT_CONFIG, context=ContextCompressionConfig(enabled=False)),
                tools=ToolCatalog((ComputerScreenshotTool(),)).select(
                    ("computer_screenshot",), context
                ),
                now=lambda: datetime(2024, 1, 1, tzinfo=timezone.utc),
            )

            agent.run("observe the desktop")

            self.assertGreaterEqual(len(provider.requests), 2)
            final_request = provider.requests[-1]
            images = [
                part
                for message in final_request.messages
                for part in message.parts
                if isinstance(part, ImagePart)
            ]
            self.assertEqual(len(images), 1)
            self.assertEqual(images[0].path, ".nosis/attachments/desktop.png")


if __name__ == "__main__":
    unittest.main()
