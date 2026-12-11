import { act, render, renderHook, waitFor } from "@testing-library/react";
import { useState, type ReactNode } from "react";
import { RefreshContext, useApi } from "./useApi";

/** A fetch stand-in that records its signal and only settles when told to. */
function pending() {
  const reqs: { signal: AbortSignal; resolve: (v: string) => void }[] = [];
  const fn = (signal: AbortSignal): Promise<string> =>
    new Promise((resolve, reject) => {
      reqs.push({ signal, resolve });
      signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
    });
  return { reqs, fn };
}

describe("useApi abort", () => {
  it("aborts the in-flight request when the key changes, and never shows an error", async () => {
    const { reqs, fn } = pending();
    const { result, rerender } = renderHook(({ k }) => useApi(k, fn), { initialProps: { k: "a" } });
    expect(reqs).toHaveLength(1);
    rerender({ k: "b" });
    expect(reqs[0]?.signal.aborted).toBe(true);
    expect(reqs[1]?.signal.aborted).toBe(false);
    await act(async () => {});
    expect(result.current.error).toBeUndefined();
    await act(async () => reqs[1]?.resolve("B"));
    await waitFor(() => expect(result.current.data).toBe("B"));
    expect(result.current.error).toBeUndefined();
  });

  it("aborts on unmount", async () => {
    const { reqs, fn } = pending();
    const { unmount } = renderHook(() => useApi("a", fn));
    unmount();
    expect(reqs[0]?.signal.aborted).toBe(true);
    await act(async () => {});
  });

  it("aborts the old request on a refresh tick and on reload", async () => {
    const { reqs, fn } = pending();
    const Wrapper = ({ children }: { children: ReactNode }) => {
      const [tick, setTick] = useState(0);
      return (
        <RefreshContext.Provider value={{ tick, bump: () => setTick((t) => t + 1), syncedAt: 0 }}>
          <button onClick={() => setTick((t) => t + 1)}>tick</button>
          {children}
        </RefreshContext.Provider>
      );
    };
    let last: ReturnType<typeof useApi<string>> | undefined;
    const { getByText } = render(<Wrapper><Probe fn={fn} out={(r) => (last = r)} /></Wrapper>);
    act(() => getByText("tick").click());
    expect(reqs[0]?.signal.aborted).toBe(true);
    act(() => last?.reload());
    expect(reqs[1]?.signal.aborted).toBe(true);
    expect(last?.error).toBeUndefined();
  });

  it("still surfaces a real error", async () => {
    const { result } = renderHook(() => useApi("a", () => Promise.reject(new Error("boom"))));
    await waitFor(() => expect(result.current.error?.message).toBe("boom"));
  });
});

function Probe({ fn, out }: { fn: (s: AbortSignal) => Promise<string>; out: (r: ReturnType<typeof useApi<string>>) => void }) {
  out(useApi("a", fn));
  return null;
}
