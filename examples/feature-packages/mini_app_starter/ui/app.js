(function () {
  var metaEl = document.getElementById("app-meta");
  var tbody = document.getElementById("items-body");
  var searchForm = document.getElementById("search-form");
  var searchInput = document.getElementById("search-input");
  var createForm = document.getElementById("create-form");
  var codeInput = document.getElementById("code-input");
  var titleInput = document.getElementById("title-input");
  var printBtn = document.getElementById("print-btn");

  function escapeHtml(text) {
    return String(text || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  async function loadMeta() {
    try {
      var meta = await window.FCCApp.requestJson("/meta");
      metaEl.textContent =
        "客户：" + meta.customerName + " · 来源：" + meta.sourceLabel + " · 当前操作员：" + meta.operator;
    } catch (err) {
      metaEl.textContent = err.message || "加载元信息失败";
    }
  }

  async function loadItems(query) {
    try {
      var path = query ? "/items?q=" + encodeURIComponent(query) : "/items";
      var data = await window.FCCApp.requestJson(path);
      if (!data.items || data.items.length === 0) {
        tbody.innerHTML = '<tr><td colspan="4" class="muted">暂无数据，可先在工作台运行一次同步任务或在下方新增。</td></tr>';
        return;
      }
      tbody.innerHTML = data.items
        .map(function (item) {
          return (
            "<tr><td>" +
            escapeHtml(item.code) +
            "</td><td>" +
            escapeHtml(item.title) +
            "</td><td>" +
            escapeHtml(item.source_label) +
            "</td><td>" +
            escapeHtml(item.updated_by) +
            "</td></tr>"
          );
        })
        .join("");
    } catch (err) {
      tbody.innerHTML = '<tr><td colspan="4" class="muted">' + escapeHtml(err.message) + "</td></tr>";
      window.FCCApp.notify("error", "数据加载失败", err.message);
    }
  }

  searchForm.addEventListener("submit", function (event) {
    event.preventDefault();
    loadItems(searchInput.value.trim());
  });

  createForm.addEventListener("submit", async function (event) {
    event.preventDefault();
    try {
      await window.FCCApp.requestJson("/items", {
        method: "POST",
        body: JSON.stringify({
          code: codeInput.value.trim(),
          title: titleInput.value.trim(),
        }),
      });
      codeInput.value = "";
      titleInput.value = "";
      window.FCCApp.notify("success", "记录已保存");
      await loadItems(searchInput.value.trim());
    } catch (err) {
      window.FCCApp.notify("error", "保存失败", err.message);
    }
  });

  printBtn.addEventListener("click", function () {
    window.FCCApp.print();
  });

  loadMeta();
  loadItems("");
})();
