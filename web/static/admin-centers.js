(() => {
  const page = document.querySelector(".am-page[data-am-title]");
  if (!page) return;

  const breadcrumb = document.getElementById("nexus-current-page");
  if (breadcrumb) breadcrumb.textContent = page.dataset.amTitle;
  const activeLink = Array.from(document.querySelectorAll(".nexus-nav a"))
    .find(link => link.pathname === location.pathname);
  if (activeLink) {
    activeLink.classList.add("is-active");
    activeLink.setAttribute("aria-current", "page");
  }

  const formatter = new Intl.DateTimeFormat("pt-BR", {
    dateStyle: "short",
    timeStyle: "short",
    timeZone: "America/Sao_Paulo",
  });
  for (const time of page.querySelectorAll("time[data-am-date]")) {
    const date = new Date(time.dateTime);
    if (!Number.isNaN(date.valueOf())) {
      time.textContent = formatter.format(date);
      time.title = formatter.format(date) + " (horário de Brasília)";
    }
  }
})();
