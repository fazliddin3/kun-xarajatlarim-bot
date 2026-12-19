const tg = window.Telegram?.WebApp;
if (tg) {
  tg.ready();
  tg.expand();
  tg.setHeaderColor("#f4f7f5");
}

const money = value => new Intl.NumberFormat("uz-UZ").format(Math.round(Number(value) || 0)) + " UZS";
const panels = ["overview", "currencyPanel", "jarsPanel", "calendarPanel"];

let transactions = JSON.parse(localStorage.getItem("miniAppTransactions") || "[]");
let calendarDate = new Date();

async function syncTransactions() {
  const initData = tg?.initData || "";
  if (!initData) return;

  try {
    const response = await fetch("/api/transactions", {
      headers: { "X-Telegram-Init-Data": initData }
    });
    if (!response.ok) return;
    const data = await response.json();
    transactions = data.transactions.map(item => ({
      type: item.type,
      amount: item.amount,
      category: item.category
    }));
    localStorage.setItem("miniAppTransactions", JSON.stringify(transactions));
    recalculate();
  } catch {
    // Keep local data when the server is temporarily unavailable.
  }
}

function recalculate() {
  const income = transactions
    .filter(item => ["kirim", "daromad", "foyda"].includes(item.type))
    .reduce((sum, item) => sum + item.amount, 0);
  const expense = transactions
    .filter(item => ["chiqim", "kredit", "qarz_berdim"].includes(item.type))
    .reduce((sum, item) => sum + item.amount, 0);
  document.getElementById("income").textContent = money(income);
  document.getElementById("expense").textContent = money(expense);
  document.getElementById("balance").textContent = money(income - expense);

  renderJars(income);
}

function renderJars(income) {
  const data = [
    ["♢", "Hayriya", 10, income * .10],
    ["↗", "Investitsiya", 20, income * .20],
    ["◆", "Jamg‘arma", 10, income * .10],
    ["★", "Kelajak", 10, income * .10],
    ["⌂", "Oila", 50, income * .50]
  ];
  document.getElementById("jars").innerHTML = data.map(([icon, name, percent, amount]) =>
    `<div class="jar"><i>${icon}</i><div><b>${name}</b><br><span>${percent}%</span></div><b>${money(amount)}</b></div>`
  ).join("");
}

function showPanel(id) {
  panels.forEach(panel => document.getElementById(panel).classList.toggle("hidden", panel !== id));
  document.querySelectorAll(".tabbar button").forEach(button =>
    button.classList.toggle("active", button.dataset.tab === id)
  );
}

async function updateClock() {
  try {
    const response = await fetch("/api/time");
    const data = await response.json();
    document.getElementById("clock").textContent = data.time;
    document.getElementById("weekday").textContent = data.weekday;
  } catch {
    const now = new Date();
    document.getElementById("clock").textContent = now.toLocaleTimeString("uz-UZ");
  }
  const now = new Date();
  document.getElementById("today").textContent = now.toLocaleDateString("uz-UZ", {
    day: "numeric", month: "long"
  });
}

async function loadCurrencies() {
  try {
    const response = await fetch("/api/currency");
    const rates = await response.json();
    const priorities = ["UZS", "USD", "EUR", "RUB", "GBP", "JPY", "CNY"];
    const currencies = [...priorities, ...Object.keys(rates).filter(code => !priorities.includes(code))];
    document.getElementById("fromCurrency").innerHTML = currencies
      .map(code => `<option value="${code}">${code}</option>`).join("");
    document.getElementById("toCurrency").innerHTML = currencies
      .map(code => `<option value="${code}">${code}</option>`).join("");
    document.getElementById("fromCurrency").value = "USD";
    document.getElementById("toCurrency").value = "UZS";
    document.getElementById("rateList").innerHTML = priorities.slice(1, 7).map(code =>
      `<div class="rate-row"><b>${code}</b><span>${Number(rates[code]?.rate).toLocaleString("uz-UZ")} UZS</span></div>`
    ).join("");
  } catch {
    document.getElementById("rateList").innerHTML = "<div class='rate-row'>Kurslar yuklanmadi</div>";
  }
}

async function convertCurrency() {
  const amount = document.getElementById("convertAmount").value;
  const source = document.getElementById("fromCurrency").value;
  const target = document.getElementById("toCurrency").value;
  try {
    const response = await fetch(`/api/convert?amount=${encodeURIComponent(amount)}&from=${source}&to=${target}`);
    const data = await response.json();
    document.getElementById("conversionResult").textContent =
      `${amount} ${source} = ${Number(data.result).toLocaleString("uz-UZ")} ${target}`;
  } catch {
    document.getElementById("conversionResult").textContent = "Konvertor ishlamadi";
  }
}

function renderCalendar() {
  const year = calendarDate.getFullYear();
  const month = calendarDate.getMonth();
  const monthNames = ["Yanvar", "Fevral", "Mart", "Aprel", "May", "Iyun", "Iyul", "Avgust", "Sentabr", "Oktabr", "Noyabr", "Dekabr"];
  document.getElementById("calendarTitle").textContent = `${monthNames[month]} ${year}`;

  const firstDay = (new Date(year, month, 1).getDay() + 6) % 7;
  const daysInMonth = new Date(year, month + 1, 0).getDate();
  const today = new Date();
  let html = ["Du", "Se", "Ch", "Pa", "Ju", "Sh", "Ya"].map(day => `<b>${day}</b>`).join("");
  for (let i = 0; i < firstDay; i++) html += "<span></span>";
  for (let day = 1; day <= daysInMonth; day++) {
    const isToday = today.getFullYear() === year && today.getMonth() === month && today.getDate() === day;
    html += `<span class="${isToday ? "today" : ""}">${day}</span>`;
  }
  document.getElementById("calendar").innerHTML = html;
}

document.querySelectorAll(".tabbar button").forEach(button =>
  button.addEventListener("click", () => showPanel(button.dataset.tab))
);

document.querySelectorAll(".quick button").forEach(button =>
  button.addEventListener("click", () => {
    if (button.dataset.action === "add") {
      document.getElementById("transactionDialog").showModal();
    } else if (button.dataset.action === "currency") {
      showPanel("currencyPanel");
    } else if (button.dataset.action === "jars") {
      showPanel("jarsPanel");
    } else {
      showPanel("calendarPanel");
    }
  })
);

document.getElementById("transactionForm").addEventListener("submit", async event => {
  if (event.submitter?.value !== "save") return;
  event.preventDefault();
  const form = new FormData(event.currentTarget);
  const transaction = {
    type: form.get("type"),
    amount: Number(form.get("amount")),
    category: form.get("category")
  };
  transactions.push(transaction);
  localStorage.setItem("miniAppTransactions", JSON.stringify(transactions));

  const initData = tg?.initData || "";
  if (initData) {
    try {
      await fetch("/api/transactions", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Telegram-Init-Data": initData
        },
        body: JSON.stringify(transaction)
      });
      await syncTransactions();
    } catch {
      // Local storage keeps the transaction available during a network interruption.
    }
  }

  recalculate();
  event.currentTarget.reset();
  document.getElementById("transactionDialog").close();
});

document.getElementById("convertButton").addEventListener("click", convertCurrency);
document.getElementById("swapCurrency").addEventListener("click", () => {
  const source = document.getElementById("fromCurrency");
  const target = document.getElementById("toCurrency");
  [source.value, target.value] = [target.value, source.value];
  convertCurrency();
});
document.getElementById("prevMonth").addEventListener("click", () => {
  calendarDate = new Date(calendarDate.getFullYear(), calendarDate.getMonth() - 1, 1);
  renderCalendar();
});
document.getElementById("nextMonth").addEventListener("click", () => {
  calendarDate = new Date(calendarDate.getFullYear(), calendarDate.getMonth() + 1, 1);
  renderCalendar();
});

recalculate();
syncTransactions();
updateClock();
loadCurrencies();
renderCalendar();
setInterval(updateClock, 1000);
