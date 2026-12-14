"use strict";

const form = document.getElementById("patient-form");
const profile = document.getElementById("patient-id");
const senderName = document.getElementById("patient-name");
const message = document.getElementById("patient-message");
const submit = document.getElementById("patient-submit");
const feedback = document.getElementById("patient-feedback");

function showFeedback(text, error = false) {
  feedback.textContent = text;
  feedback.classList.toggle("error", error);
  feedback.hidden = false;
}

async function request(url, options) {
  const response = await fetch(url, options);
  const body = await response.json();
  if (!response.ok) throw Error(body.error || "The request could not be completed.");
  return body;
}

request("/api/patients").then(({ patients }) => {
  for (const patient of patients) {
    profile.add(new Option(patient.name + " (" + patient.id + ")", patient.id));
  }
}).catch(() => showFeedback("Preloaded profiles are unavailable. You can still send as a new patient.", true));

profile.addEventListener("change", () => {
  const isNew = profile.value === "new";
  document.getElementById("new-patient").hidden = !isNew;
  senderName.required = isNew;
});

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (submit.disabled) return;
  submit.disabled = true;
  feedback.hidden = true;
  try {
    const result = await request("/api/messages", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(profile.value === "new"
        ? { sender_name: senderName.value, text: message.value }
        : { patient_id: profile.value, text: message.value }),
    });
    message.value = "";
    showFeedback("Message sent to the staff inbox. Reference " + result.message_id + ".");
  } catch (error) {
    showFeedback(error.message, true);
  } finally {
    submit.disabled = false;
  }
});
