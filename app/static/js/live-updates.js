window.addEventListener("beforeunload", () => {
  storeValue(`${SCROLL_STORAGE_PREFIX}${currentTab}`, String(window.scrollY));
  if (activityEventSource !== null) activityEventSource.close();
});

function isEventForUser(event) {
  if (event.target_role === "all") return true;
  if (!APPROVER_ROLES.includes(currentUser?.role)) {
    return event.target_role === currentUser?.role;
  }
  const level = APPROVER_ROLES.indexOf(event.target_role) + 1;
  const invoice = invoices.find(item => item.id === event.invoice_id);
  return level > 0 && Boolean(invoice) && isAssignedApprover(invoice, level);
}

async function pollActivity() {
  try {
    const url = lastActivityId === null
      ? "/api/activity"
      : `/api/activity?since_id=${lastActivityId}`;
    const response = await fetch(url);
    if (!response.ok) return;
    const events = await response.json();
    if (!events.length) return;
    lastActivityId = events[events.length - 1].id;
    // Load first: the invoice says whether an approver's event is for them.
    if (events.some(event => event.invoice_id)) await loadInvoices();
    for (const event of events) {
      if (isEventForUser(event)) {
        showToast(event.message, event.event_type.includes("error") || event.event_type === "rejected");
      }
    }
  } catch (error) {
    // Network errors are ignored; polling retries on the next tick.
  }
}

async function initActivityCursor() {
  // Start from the newest event so existing history is not
  // replayed as toasts (/api/activity returns the oldest first).
  try {
    const response = await fetch("/api/activity/latest");
    if (!response.ok) { lastActivityId = 0; return; }
    const body = await response.json();
    lastActivityId = Number(body.latest_id) || 0;
  } catch (error) {
    lastActivityId = 0;
  }
}

function connectLiveUpdates() {
  if (activityEventSource !== null) activityEventSource.close();
  activityEventSource = new EventSource(
    `/api/activity/stream?since_id=${lastActivityId || 0}`
  );
  activityEventSource.addEventListener("invoice-update", async () => {
    await pollActivity();
    if (
      currentUser?.role === "admin" &&
      document.getElementById("admin-bi-metrics").open
    ) {
      if (metricsRefreshTimer !== null) {
        window.clearTimeout(metricsRefreshTimer);
      }
      metricsRefreshTimer = window.setTimeout(loadMetrics, 3000);
    }
  });
}

function startPolling() {
  stopPolling();
  activityPollTimer = window.setInterval(pollActivity, 30000);
  invoicePollTimer = window.setInterval(loadInvoices, 120000);
}

function stopPolling() {
  if (activityPollTimer !== null) window.clearInterval(activityPollTimer);
  if (invoicePollTimer !== null) window.clearInterval(invoicePollTimer);
  activityPollTimer = null;
  invoicePollTimer = null;
}

// Stops polling and closes the live-update stream (hidden tab, sign-out).
function stopLiveUpdates() {
  stopPolling();
  if (activityEventSource !== null) activityEventSource.close();
  activityEventSource = null;
}

// Background tabs stop polling and close the live-update stream;
// returning to the tab refreshes once and resumes both.
document.addEventListener("visibilitychange", () => {
  if (!currentUser) return;
  if (document.visibilityState === "visible") {
    loadInvoices();
    pollActivity().then(() => {
      if (currentUser && !document.hidden) connectLiveUpdates();
    });
    startPolling();
  } else {
    stopLiveUpdates();
  }
});
