import { afterEach, describe, expect, it, vi } from "vitest";
import { createServiceToken, deleteInfluxData, fetchSettings, interpretVoiceCommand, listHistoricalVehicles, listServiceTokens, login, revokeServiceToken, synthesizeVoiceFeedback, updateDeconflictionSettings, updateServiceToken, updateSettings } from "./api";

afterEach(() => {
  vi.restoreAllMocks();
});

describe("authenticated API requests", () => {
  it("includes credentials when logging in so the auth cookie is stored", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ ok: true }), { status: 200 }),
    );

    await login("admin", "admin");

    expect(fetchMock).toHaveBeenCalledWith(
      "/api/auth/login",
      expect.objectContaining({ credentials: "include" }),
    );
  });

  it("includes credentials on authenticated API calls", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ message_retention_seconds: 60 }), { status: 200 }),
    );

    await fetchSettings();

    expect(fetchMock).toHaveBeenCalledWith(
      "/api/settings",
      expect.objectContaining({ credentials: "include" }),
    );
  });

  it("sends settings as authenticated JSON PUT requests", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async (_input, init) =>
      new Response(init?.body as string, { status: 200 }),
    );
    expect(await updateSettings({ rtb_altitude_m: 0 })).toEqual({ rtb_altitude_m: 0 });
    expect(fetchMock).toHaveBeenLastCalledWith("/api/settings", {
      credentials: "include", method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ rtb_altitude_m: 0 }),
    });
    expect(await updateDeconflictionSettings({ enabled: false })).toEqual({ enabled: false });
    expect(fetchMock).toHaveBeenLastCalledWith("/api/deconfliction/settings", expect.objectContaining({ method: "PUT" }));
  });

  it("preserves useful errors when a settings request is rejected", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(null, { status: 403 }));
    await expect(updateSettings({ rtb_altitude_m: 30 })).rejects.toThrow("settings update failed: 403");
    await expect(updateDeconflictionSettings({ enabled: true })).rejects.toThrow("deconfliction settings update failed: 403");
  });

  it("loads historical vehicle IDs with the authenticated API session", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ vehicles: ["boat-01"], retention_seconds: 600 }), { status: 200 }),
    );

    await expect(listHistoricalVehicles()).resolves.toEqual({ vehicles: ["boat-01"], retention_seconds: 600 });
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/openmct/vehicles",
      expect.objectContaining({ credentials: "include" }),
    );
  });

  it("clears InfluxDB data through the authenticated delete endpoint", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(null, { status: 200 }));

    await expect(deleteInfluxData()).resolves.toBeUndefined();
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/influxdb/data",
      expect.objectContaining({
        credentials: "include",
        method: "DELETE",
        body: JSON.stringify({ confirmation: "DELETE" }),
      }),
    );
  });

  it("uploads voice audio and the selected map location through the authenticated API", async () => {
    const preview = {
      vehicle_id: "DroneJr",
      command: { type: "rtb" },
      summary: "Return DroneJr to the YP-role vessel (YP689).",
      requires_confirmation: true,
    };
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify(preview), { status: 200 }),
    );
    const audio = new Blob(["recording"], { type: "audio/webm;codecs=opus" });

    await expect(interpretVoiceCommand(audio, { latitude: 38.9, longitude: -76.4 })).resolves.toEqual(preview);
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/voice/interpret?selected_latitude=38.9&selected_longitude=-76.4",
      expect.objectContaining({
        credentials: "include",
        method: "POST",
        headers: { "Content-Type": "audio/webm;codecs=opus" },
        body: audio,
      }),
    );
  });

  it("requests authenticated offline speech and returns the WAV bytes", async () => {
    const audio = new ArrayBuffer(8);
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(audio, { status: 200 }));

    await expect(synthesizeVoiceFeedback("Vehicle connected.")).resolves.toEqual(audio);
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/voice/speak",
      expect.objectContaining({
        credentials: "include",
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: "Vehicle connected." }),
      }),
    );
  });

  it("creates, lists, updates, and revokes service tokens with user binding and expiry options", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(
        new Response(JSON.stringify({
          ok: true,
          message: "Service account 'operator' created",
          token: "jwt-token-value",
          username: "operator",
          permissions: ["read_telemetry"],
          expires_at: "2027-03-04T00:00:00Z",
        }), { status: 200 }),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({
          tokens: [{
            name: "my-key",
            username: "operator",
            created_by: "operator",
            created_at: "2026-12-04T00:00:00Z",
            expires_at: "2027-03-04T00:00:00Z",
            revoked: false,
            token: "jwt-token-value",
          }],
        }), { status: 200 }),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({
          ok: true,
          name: "my-key",
          username: "operator",
          expires_at: "2027-06-04T00:00:00Z",
          token: "rotated-jwt-token",
        }), { status: 200 }),
      )
      .mockResolvedValueOnce(new Response(JSON.stringify({ ok: true }), { status: 200 }));

    const created = await createServiceToken("my-key", { username: "operator", expiresDays: 90 });
    expect(created.token).toBe("jwt-token-value");
    expect(fetchMock).toHaveBeenNthCalledWith(
      1,
      "/api/auth/service-tokens",
      expect.objectContaining({
        credentials: "include",
        method: "POST",
        body: JSON.stringify({ name: "my-key", expires_days: 90, username: "operator" }),
      }),
    );

    const tokens = await listServiceTokens();
    expect(tokens).toHaveLength(1);
    expect(tokens[0].token).toBe("jwt-token-value");
    expect(fetchMock).toHaveBeenNthCalledWith(
      2,
      "/api/auth/service-tokens?include_token=true",
      expect.objectContaining({ credentials: "include" }),
    );

    const updated = await updateServiceToken("my-key", 180);
    expect(updated.token).toBe("rotated-jwt-token");
    expect(fetchMock).toHaveBeenNthCalledWith(
      3,
      "/api/auth/service-tokens/my-key",
      expect.objectContaining({
        credentials: "include",
        method: "PUT",
        body: JSON.stringify({ expires_days: 180 }),
      }),
    );

    await expect(revokeServiceToken("my-key")).resolves.toBeUndefined();
    expect(fetchMock).toHaveBeenNthCalledWith(
      4,
      "/api/auth/service-tokens/my-key",
      expect.objectContaining({ credentials: "include", method: "DELETE" }),
    );
  });
});
