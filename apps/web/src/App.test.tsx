// @vitest-environment jsdom
import { beforeEach, afterEach, vi, it, expect } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { App } from "./App";
import { Library } from "./host";
import type { Api, Machine, Config } from "./api";

beforeEach(() => {
  HTMLDialogElement.prototype.showModal = function () {
    this.open = true;
  };
  HTMLDialogElement.prototype.close = function () {
    this.open = false;
  };
});
afterEach(cleanup);

it("imports through the form, previews the preserved extensions and saves only on confirmation", async () => {
  const doc: Config = {
    engine: "work",
    data: { os: "ubuntu", name: "work", cpus: 2, extra: "kept" },
    revision: null,
  };
  const vm = {
    name: "work",
    id: "abc",
    managed: true,
    engine: "work",
    os: "ubuntu",
    state: "stopped",
    warnings: [],
    memory: 1024,
    cpus: 2,
  } as unknown as Machine;
  const save = vi.fn(async () => "abc");
  const execute = vi.fn();
  const api = {
    environment: async () => [null, []],
    report: async () => ({
      machines: save.mock.calls.length ? [vm] : [],
      warnings: [],
    }),
    pick: async () => "work.json",
    importFile: async () => doc,
    preview: async () => vm,
    save,
    execute,
  } as unknown as Api;
  const host = new Library(api);
  const user = userEvent.setup();
  render(<App host={host} />);
  await screen.findByText("创建第一台虚拟机");
  await user.click(screen.getAllByRole("button", { name: "导入配置" })[0]);
  await user.click(await screen.findByText("编辑 JSON"));
  const text = screen.getByRole("textbox", {
    name: "原始 JSON",
  }) as HTMLTextAreaElement;
  expect(JSON.parse(text.value)).toEqual(doc.data);
  await user.click(screen.getByText("检查配置"));
  await screen.findByText("确认配置");
  expect(save).not.toHaveBeenCalled();
  await user.click(screen.getByText("保存配置"));
  await screen.findByRole("heading", { name: "work" });
  expect(save).toHaveBeenCalledExactlyOnceWith(doc, null);
  expect(execute).not.toHaveBeenCalled();
  host.close();
});
