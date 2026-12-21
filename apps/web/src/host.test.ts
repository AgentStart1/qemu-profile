import { describe, it, expect, vi } from "vitest";
import type { Api, Machine, Report, Config, Environment } from "./api";
import { Library, Screen, type Scheduler, type Editor } from "./host";

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((r) => {
    resolve = r;
  });
  return { resolve, promise };
}
const timer: Scheduler = { now: () => 37, later: vi.fn(() => vi.fn()) };
const fixture: Machine = {
  id: "a".repeat(24),
  name: "one",
  state: "stopped",
  engine: "disk",
  os: "disk",
  cpus: 1,
  memory: 512,
  graphical: true,
  managed: true,
  diskPresent: false,
  screenAvailable: false,
  sshPort: null,
  servicePort: null,
  qmpPort: null,
  sshReady: null,
  serviceReady: null,
  diskSize: "1G",
  pid: null,
  busy: false,
  dedicated: false,
  accelerator: "tcg",
  launch: null,
  revision: "v1",
  warnings: [],
};
const stub = (methods: Partial<Api>): Api =>
  ({
    environment: async () => [{} as Environment, []],
    report: async () => ({ machines: [fixture], warnings: [] }),
    ...methods,
  }) as Api;
const doc: Config = {
  data: { name: "one", state_dir: "/machines/one", extra: true },
  engine: "work",
  revision: null,
};
function current(host: Library): Editor {
  const modal = host.getSnapshot().modal;
  if (modal?.kind !== "editor") throw Error("Missing editor");
  return modal.value;
}

describe("Library", () => {
  it("keeps only the most recent inventory when concurrent requests complete in reverse", async () => {
    const old = deferred<Report>();
    const api = stub({
      report: vi
        .fn()
        .mockReturnValueOnce(old.promise)
        .mockResolvedValue({ machines: [fixture], warnings: [] }),
    });
    const host = new Library(api, timer);
    host.setVisible(true);
    expect(host.getSnapshot().loading).toBe(true);
    await host.refresh();
    old.resolve({ machines: [], warnings: [] });
    await Promise.resolve();
    await Promise.resolve();
    expect(host.getSnapshot().report.machines).toEqual([fixture]);
    host.close();
  });
  it("does not reopen a dismissed editor when a preview arrives", async () => {
    const pending = deferred<Machine>();
    const host = new Library(stub({ preview: () => pending.promise }), timer);
    const work = host.review({ doc, source: "Ubuntu", raw: null, edit: null });
    host.dismiss();
    pending.resolve(fixture);
    await work;
    expect(host.getSnapshot().modal).toBeNull();
  });
  it("changing a suggested name after clearing it keeps the instance parent", () => {
    const host = new Library(stub({}), timer);
    host.change(
      { doc, source: "Ubuntu Server", raw: null, edit: null },
      "name",
      "",
    );
    host.change(current(host), "name", "next");
    expect(current(host).doc.data).toEqual({
      name: "next",
      state_dir: "/machines/next",
      extra: true,
    });
  });
  it("renaming an imported machine never redirects its state directory", async () => {
    const host = new Library(
      stub({ pick: async () => "vm.json", importFile: async () => doc }),
      timer,
    );
    await host.importFile();
    host.change(current(host), "name", "next");
    expect(current(host).doc.data.state_dir).toBe("/machines/one");
  });
  it("keeps expected digests on checksum mismatch", async () => {
    const host = new Library(stub({ hash: async () => "f".repeat(64) }), timer);
    const e = {
      doc: { ...doc, data: { ...doc.data, media_sha256: "a".repeat(64) } },
      source: "Ubuntu",
      raw: null,
      edit: null,
    };
    host.setEditor(e);
    await host.hash(e, "fixture");
    expect(current(host).doc.data.media_sha256).toBe("a".repeat(64));
    expect(host.getSnapshot().error).toContain("不一致");
  });
  it("guards the action with the launch and revision from the confirmation", async () => {
    const task = deferred<void>();
    const execute = vi.fn(() => task.promise);
    const host = new Library(stub({ execute }), timer);
    host.confirm(fixture, "start");
    const done = host.execute();
    expect(host.getSnapshot().jobs[fixture.id]).toBe("启动中");
    await host.execute();
    expect(execute).toHaveBeenCalledExactlyOnceWith(fixture, "start", null);
    task.resolve();
    await done;
    expect(host.getSnapshot().jobs).toEqual({});
  });
});

describe("Screen", () => {
  it("discards late frames and cancels future captures when hidden", async () => {
    const pending = deferred<string>();
    const schedule = vi.fn(() => vi.fn());
    const screen = new Screen(
      stub({ screen: () => pending.promise }),
      "vm",
      "launch",
      100,
      { ...timer, later: schedule },
    );
    screen.setVisible(true);
    screen.setVisible(false);
    pending.resolve("late");
    await pending.promise;
    expect(screen.getSnapshot().png).toBeNull();
    expect(schedule).not.toHaveBeenCalled();
  });
  it("retains the last successful frame after a failed refresh", async () => {
    const screen = new Screen(
      stub({
        screen: vi
          .fn()
          .mockResolvedValueOnce("png")
          .mockRejectedValueOnce("offline"),
      }),
      "vm",
      null,
      100,
      timer,
    );
    screen.setVisible(true);
    await Promise.resolve();
    await screen.refresh();
    expect(screen.getSnapshot()).toEqual({
      at: 37,
      png: "png",
      error: "offline",
      loading: false,
    });
    screen.setVisible(false);
  });
});
