import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { request } from "../../api/request";
import InferenceAdmin from "./InferenceAdmin";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock("../../api/request", () => ({ request: vi.fn() }));
vi.mock("../../utils/antdMessage", () => ({
  message: { success: vi.fn() },
}));

it("publishes additional model IDs and can clear an already published capability", async () => {
  const state = {
    etag: "revision",
    enabled: true,
    base_url: "https://fixture.example/v1",
    default_model: "chat",
    models: [
      { id: "chat", task: "chat" },
      { id: "previous-embedding", task: "embedding" },
      { id: "aliyun/image", task: "image" },
    ],
    stream_usage: false,
    key_configured: true,
    max_output_tokens: 8192,
    requests_per_minute: 20,
    concurrent_per_user: 2,
    capabilities: {
      embedding: "previous-embedding",
      stt: "speech-recognition",
    },
  };
  vi.mocked(request).mockResolvedValue(state);
  render(<InferenceAdmin />);
  await screen.findByText("previous-embedding");
  fireEvent.mouseDown(screen.getByLabelText("models.embeddingModelsTab"));
  fireEvent.click(await screen.findByText("companion.modelServiceUnpublished"));
  fireEvent.mouseDown(screen.getByLabelText("companion.modelServiceImage"));
  fireEvent.click(
    await screen.findByText("aliyun/image", {
      selector: ".ant-select-item-option-content",
    }),
  );
  fireEvent.click(
    screen.getByRole("button", { name: "companion.saveModelService" }),
  );
  await waitFor(() => {
    const requestOptions = vi.mocked(request).mock.calls[1]?.[1];
    expect(requestOptions?.method).toBe("PUT");
    const body = JSON.parse(String(requestOptions?.body));
    expect(body.capabilities).toEqual({
      embedding: "",
      image: "aliyun/image",
      video: "",
      stt: "speech-recognition",
      tts: "",
      tts_voice: "",
    });
    expect(body).not.toHaveProperty("api_key");
  });
});
