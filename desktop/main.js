// StomaAI PRO для компьютера.
// Программа открывает рабочее приложение (Streamlit Cloud) в своем окне.
// Все данные и логика остаются на сервере, поэтому обновления приложения
// приходят сами: переустанавливать программу не нужно.

const { app, BrowserWindow, Menu, shell, ipcMain, dialog } = require("electron");
const fs = require("fs");
const path = require("path");

const DEFAULTS = require("./config.json");
const ICON = path.join(__dirname, "build", "icon.png");
const PAGES = path.join(__dirname, "pages");

// Домены, которые открываются внутри окна. Остальные ссылки (Telegram,
// Payme, Click и т. п.) открываются в обычном браузере.
const INTERNAL_SUFFIXES = [".streamlit.app", ".streamlit.io"];

let win = null;

// ---------- Настройки ----------

function settingsFile() {
  return path.join(app.getPath("userData"), "settings.json");
}

function readJson(file) {
  try {
    return JSON.parse(fs.readFileSync(file, "utf8"));
  } catch {
    return {};
  }
}

function writeJson(file, data) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, JSON.stringify(data, null, 2), "utf8");
}

function normalizeUrl(raw) {
  let s = String(raw || "").trim();
  if (!s) return "";
  if (!/^https?:\/\//i.test(s)) s = "https://" + s;
  try {
    const u = new URL(s);
    if (u.protocol !== "https:" && u.protocol !== "http:") return "";
    return u.origin + (u.pathname === "/" ? "" : u.pathname.replace(/\/+$/, ""));
  } catch {
    return "";
  }
}

function appUrl() {
  return normalizeUrl(readJson(settingsFile()).appUrl) || normalizeUrl(DEFAULTS.appUrl);
}

function isInternal(target) {
  try {
    const u = new URL(target);
    if (u.protocol === "file:") return true;
    if (u.protocol !== "https:" && u.protocol !== "http:") return false;
    const home = new URL(appUrl());
    if (u.host === home.host) return true;
    return INTERNAL_SUFFIXES.some((s) => u.hostname.endsWith(s));
  } catch {
    return false;
  }
}

function openExternal(target) {
  try {
    const u = new URL(target);
    if (["https:", "http:", "mailto:", "tel:", "tg:"].includes(u.protocol)) {
      shell.openExternal(target);
    }
  } catch {
    /* некорректная ссылка: ничего не делаем */
  }
}

// ---------- Размер и положение окна ----------

function windowStateFile() {
  return path.join(app.getPath("userData"), "window.json");
}

function saveWindowState() {
  if (!win || win.isDestroyed()) return;
  const state = { maximized: win.isMaximized(), bounds: win.getNormalBounds() };
  try {
    writeJson(windowStateFile(), state);
  } catch {
    /* не критично */
  }
}

// ---------- Окно ----------

function loadHome() {
  if (win) win.loadURL(appUrl());
}

function showPage(name, query) {
  if (win) win.loadFile(path.join(PAGES, name), { query: query || {} });
}

function fromLocalPage(event) {
  // Служебные команды принимаем только от своих страниц, не от сайта.
  return event.senderFrame && event.senderFrame.url.startsWith("file://");
}

function createWindow() {
  const state = readJson(windowStateFile());
  const bounds = state.bounds || {};

  win = new BrowserWindow({
    width: bounds.width || 1366,
    height: bounds.height || 860,
    x: bounds.x,
    y: bounds.y,
    minWidth: 900,
    minHeight: 600,
    title: "StomaAI PRO",
    icon: ICON,
    backgroundColor: "#ffffff",
    show: false,
    autoHideMenuBar: false,
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      spellcheck: true,
    },
  });

  if (state.maximized) win.maximize();
  win.once("ready-to-show", () => win.show());
  win.on("close", saveWindowState);
  win.on("closed", () => {
    win = null;
  });

  const wc = win.webContents;
  wc.session.setSpellCheckerLanguages(["ru", "en-US"]);

  // Сайт может поменять заголовок, оставляем имя программы.
  win.on("page-title-updated", (e) => {
    e.preventDefault();
    win.setTitle("StomaAI PRO");
  });

  // Новые вкладки: свои адреса в этом окне, чужие в браузере.
  wc.setWindowOpenHandler(({ url }) => {
    if (url.startsWith("blob:") || url.startsWith("data:")) {
      return {
        action: "allow",
        overrideBrowserWindowOptions: { icon: ICON, autoHideMenuBar: true },
      };
    }
    if (isInternal(url)) wc.loadURL(url);
    else openExternal(url);
    return { action: "deny" };
  });

  wc.on("will-navigate", (e, url) => {
    if (!isInternal(url)) {
      e.preventDefault();
      openExternal(url);
    }
  });

  // Нет интернета или сервер не отвечает: показываем понятную страницу.
  wc.on("did-fail-load", (_e, code, desc, url, isMainFrame) => {
    if (!isMainFrame || code === -3) return; // -3: загрузку прервали сами
    if (url && url.startsWith("file://")) return;
    showPage("offline.html", { code: String(code), desc: desc || "" });
  });

  // Сохранение PDF и других файлов: стандартное окно «Сохранить как».
  wc.session.on("will-download", (_e, item) => {
    item.once("done", (_ev, st) => {
      if (st === "completed") {
        const file = item.getSavePath();
        dialog
          .showMessageBox(win, {
            type: "info",
            title: "Файл сохранен",
            message: "Файл сохранен:\n" + file,
            buttons: ["Открыть", "Показать в папке", "OK"],
            defaultId: 2,
            cancelId: 2,
          })
          .then(({ response }) => {
            if (response === 0) shell.openPath(file);
            if (response === 1) shell.showItemInFolder(file);
          });
      }
    });
  });

  // Правая кнопка мыши: копировать, вставить, исправить опечатку.
  wc.on("context-menu", (_e, p) => {
    const items = [];
    for (const s of (p.dictionarySuggestions || []).slice(0, 5)) {
      items.push({ label: s, click: () => wc.replaceMisspelling(s) });
    }
    if (items.length) items.push({ type: "separator" });
    if (p.isEditable) {
      items.push(
        { label: "Вырезать", role: "cut", enabled: p.editFlags.canCut },
        { label: "Копировать", role: "copy", enabled: p.editFlags.canCopy },
        { label: "Вставить", role: "paste", enabled: p.editFlags.canPaste },
        { type: "separator" },
        { label: "Выделить все", role: "selectAll" }
      );
    } else if (p.selectionText && p.selectionText.trim()) {
      items.push({ label: "Копировать", role: "copy" });
    }
    if (p.linkURL) {
      items.push({ label: "Открыть ссылку в браузере", click: () => openExternal(p.linkURL) });
    }
    if (p.mediaType === "image" && p.srcURL) {
      items.push({ label: "Сохранить картинку…", click: () => wc.downloadURL(p.srcURL) });
    }
    if (items.length) Menu.buildFromTemplate(items).popup({ window: win });
  });

  loadHome();
}

// ---------- Меню ----------

function buildMenu() {
  const wc = () => (win ? win.webContents : null);
  const template = [
    {
      label: "Программа",
      submenu: [
        { label: "Главная", accelerator: "Alt+Home", click: loadHome },
        {
          label: "Обновить страницу",
          accelerator: "F5",
          click: () => {
            const c = wc();
            if (!c) return;
            if (c.getURL().startsWith("file://")) loadHome();
            else c.reload();
          },
        },
        {
          label: "Назад",
          accelerator: "Alt+Left",
          click: () => wc() && wc().navigationHistory.canGoBack() && wc().navigationHistory.goBack(),
        },
        { type: "separator" },
        { label: "Печать…", accelerator: "CmdOrCtrl+P", click: () => wc() && wc().print() },
        { type: "separator" },
        { label: "Адрес приложения…", click: () => showPage("settings.html") },
        { type: "separator" },
        { label: "Выход", role: "quit" },
      ],
    },
    {
      label: "Правка",
      submenu: [
        { label: "Отменить", role: "undo" },
        { label: "Повторить", role: "redo" },
        { type: "separator" },
        { label: "Вырезать", role: "cut" },
        { label: "Копировать", role: "copy" },
        { label: "Вставить", role: "paste" },
        { label: "Выделить все", role: "selectAll" },
      ],
    },
    {
      label: "Вид",
      submenu: [
        { label: "Крупнее", role: "zoomIn", accelerator: "CmdOrCtrl+=" },
        { label: "Мельче", role: "zoomOut" },
        { label: "Обычный размер", role: "resetZoom" },
        { type: "separator" },
        { label: "Во весь экран", role: "togglefullscreen" },
      ],
    },
    {
      label: "Справка",
      submenu: [
        {
          label: "Открыть в браузере",
          click: () => {
            const c = wc();
            const u = c && c.getURL();
            openExternal(u && !u.startsWith("file://") ? u : appUrl());
          },
        },
        {
          label: "О программе",
          click: () =>
            dialog.showMessageBox(win, {
              type: "info",
              title: "О программе",
              message: "StomaAI PRO " + app.getVersion(),
              detail:
                "Программа открывает приложение клиники по адресу:\n" +
                appUrl() +
                "\n\nОбновления приложения приходят автоматически.",
              icon: ICON,
            }),
        },
        { type: "separator" },
        { label: "Инструменты разработчика", accelerator: "CmdOrCtrl+Shift+I", role: "toggleDevTools" },
      ],
    },
  ];
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

// ---------- Команды от служебных страниц ----------

ipcMain.handle("get-url", (e) => (fromLocalPage(e) ? appUrl() : null));

ipcMain.handle("save-url", (e, raw) => {
  if (!fromLocalPage(e)) return { ok: false, error: "Нет доступа" };
  const url = normalizeUrl(raw);
  if (!url) return { ok: false, error: "Похоже, адрес написан с ошибкой" };
  const s = readJson(settingsFile());
  s.appUrl = url;
  writeJson(settingsFile(), s);
  loadHome();
  return { ok: true, url };
});

ipcMain.handle("retry", (e) => {
  if (fromLocalPage(e)) loadHome();
});

ipcMain.handle("open-settings", (e) => {
  if (fromLocalPage(e)) showPage("settings.html");
});

// ---------- Запуск ----------

if (!app.requestSingleInstanceLock()) {
  // Программа уже открыта: показываем существующее окно.
  app.quit();
} else {
  app.on("second-instance", () => {
    if (!win) return;
    if (win.isMinimized()) win.restore();
    win.focus();
  });

  app.whenReady().then(() => {
    app.setAppUserModelId("uz.stomaai.pro");
    buildMenu();
    createWindow();
  });

  app.on("window-all-closed", () => app.quit());
}
