import { useRef, useState } from "react";
import { ErrorState } from "../components/AsyncStates.jsx";
import { executeReadOnlyAgent } from "../services/api.js";

const QUICK_QUESTIONS = [
  "Which licenses expire next month?",
  "Show licenses assigned to employee EMP5001.",
  "How many licenses are expiring in December?",
];

const WRITE_OR_EMAIL_REQUEST = /\b(add|create|edit|update|change|delete|remove|renew|extend|import|upload|export|send|email|e-mail|draft|write|modify)\b/i;
const EMPLOYEE_ID = /\b[A-Z][A-Z0-9_-]{1,31}\d[A-Z0-9_-]*\b/i;
const MONTH_NAME = /\b(january|february|march|april|may|june|july|august|september|october|november|december)\b/i;
const MONTH_INDEX = {
  january: 1,
  february: 2,
  march: 3,
  april: 4,
  may: 5,
  june: 6,
  july: 7,
  august: 8,
  september: 9,
  october: 10,
  november: 11,
  december: 12,
};

function agentPrompt(question) {
  const employeeId = question.match(EMPLOYEE_ID)?.[0];
  if (/\b(next month|next \d+ months?|monthly forecast|forecast)\b/i.test(question)) {
    return {
      toolFamily: "forecast",
      prompt: `Forecast monthly expiry counts using verified SQLite records. Answer this read-only question: ${question}`,
    };
  }
  if (employeeId) {
    return {
      toolFamily: "employee",
      prompt: `Get employee details for employee ID ${employeeId}. Use only the employee and license data returned by SQLite to answer: ${question}`,
    };
  }
  if (/\b(employee|staff|department)\b/i.test(question)) {
    return {
      toolFamily: "employees",
      prompt: `List employees matching the user's read-only question. Use only employee records returned by SQLite: ${question}`,
    };
  }
  if (MONTH_NAME.test(question) || /\b(license|licence|expiry|expir(?:e|es|ing)|end date|status|count|how many)\b/i.test(question)) {
    return {
      toolFamily: "licenses",
      prompt: `Read license records from SQLite and answer this read-only question using only those records: ${question}`,
    };
  }
  return null;
}

function formatToolAnswer(question, result) {
  const data = result.result || {};
  if (
    !result.tool_executed
    || result.report?.["FINAL VERIFICATION"] !== "VERIFIED"
  ) {
    return {
      text: "No verified database result was produced, so no factual answer is shown. Try rephrasing or retry later.",
      data: null,
    };
  }

  if (result.tool_selected === "get_employee") {
    if (!data.found) {
      return { text: `No employee record was found for ${data.employee_id}.`, data: null };
    }
    return {
      text: `Found ${data.employee_name} (${data.employee_id})${data.department ? ` in ${data.department}` : ""}, with ${data.licenses?.length || 0} associated license(s).`,
      data,
    };
  }

  if (result.tool_selected === "list_employees") {
    return {
      text: `Found ${data.count ?? data.employees?.length ?? 0} matching employee record(s).`,
      data,
    };
  }

  if (result.tool_selected === "get_license_records") {
    const records = Array.isArray(data.records) ? data.records : [];
    const monthName = question.match(MONTH_NAME)?.[0]?.toLocaleLowerCase();
    const requestedYear = question.match(/\b20\d{2}\b/)?.[0];
    const filteredRecords = monthName
      ? records.filter((record) => {
        const [year, month] = (record.end_date || "").split("-").map(Number);
        return month === MONTH_INDEX[monthName]
          && (!requestedYear || year === Number(requestedYear))
          && record.status !== "EXPIRED";
      })
      : records;
    const monthDescription = monthName
      ? ` in ${monthName[0].toLocaleUpperCase()}${monthName.slice(1)}${requestedYear ? ` ${requestedYear}` : ""}`
      : "";
    return {
      text: `${filteredRecords.length} verified license record(s)${monthDescription} match the request.`,
      data: { count: filteredRecords.length, records: filteredRecords.slice(0, 25), truncated: filteredRecords.length > 25 },
    };
  }

  if (result.tool_selected === "get_monthly_expiry_forecast") {
    const months = data.monthly_known_expiry_counts || [];
    const selectedMonths = /\b(next month|following month)\b/i.test(question)
      ? months.slice(0, 1)
      : months;
    const total = selectedMonths.reduce((sum, month) => sum + month.known_expiry_count, 0);
    const breakdown = selectedMonths
      .map((month) => `${month.month}: ${month.known_expiry_count}`)
      .join(", ");
    return {
      text: `Verified known expiries: ${total}${breakdown ? ` (${breakdown})` : ""}. These are stored End Dates, not statistical predictions.`,
      data: { months: selectedMonths, limitation: data.limitation },
    };
  }

  return {
    text: "The agent did not return a supported database result. No factual answer is shown.",
    data: null,
  };
}

export default function AIAssistant() {
  const [question, setQuestion] = useState("");
  const [messages, setMessages] = useState([]);
  const [working, setWorking] = useState(false);
  const [error, setError] = useState("");
  const transcriptEnd = useRef(null);

  const ask = async (event) => {
    event.preventDefault();
    const text = question.trim();
    if (!text || working) return;
    setQuestion("");
    setError("");

    if (WRITE_OR_EMAIL_REQUEST.test(text)) {
      setMessages((current) => [...current, {
        role: "user",
        text,
      }, {
        role: "assistant",
        text: "I can answer read-only employee and license questions here. Use Employee Management or License Management for changes. This chat cannot send email.",
      }]);
      return;
    }

    const prompt = agentPrompt(text);
    if (!prompt) {
      setMessages((current) => [...current, {
        role: "user",
        text,
      }, {
        role: "assistant",
        text: "Please ask a read-only question about employees, licenses, or expiry counts.",
      }]);
      return;
    }

    setMessages((current) => [...current, { role: "user", text }, { role: "assistant", text: "", pending: true }]);
    setWorking(true);
    try {
      const result = await executeReadOnlyAgent(prompt.prompt, prompt.toolFamily);
      const answer = formatToolAnswer(text, result);
      setMessages((current) => current.map((message, index) => (
        index === current.length - 1
          ? {
            role: "assistant",
            text: answer.text,
            data: answer.data,
            verification: result.report?.["FINAL VERIFICATION"] || result.model_call_status || "Completed",
          }
          : message
      )));
    } catch (requestError) {
      setMessages((current) => current.slice(0, -1));
      setError(requestError.message || "The assistant could not complete the request.");
    } finally {
      setWorking(false);
      requestAnimationFrame(() => transcriptEnd.current?.scrollIntoView({ block: "nearest" }));
    }
  };

  return (
    <section className="page-section">
      <div className="page-heading">
        <div>
          <p className="eyebrow">DATABASE-GROUNDED ASSISTANCE</p>
          <h1>AI Assistant</h1>
          <p className="muted">Ask questions about employee and license records.</p>
        </div>
      </div>

      <p className="assistant-safety" role="note">
        Read-only chat. Answers use the existing backend agent and validated database tools;
        the assistant cannot run arbitrary SQL, change records, or send email. Use the
        management pages for changes.
      </p>

      <section className="surface-card assistant-chat" aria-label="AI Assistant chat">
        <div className="assistant-chat__suggestions" aria-label="Example questions">
          {QUICK_QUESTIONS.map((item) => (
            <button
              className="button button--secondary button--small"
              type="button"
              key={item}
              onClick={() => setQuestion(item)}
              disabled={working}
            >
              {item}
            </button>
          ))}
        </div>

        <div className="assistant-chat__messages" aria-live="polite">
          {messages.length === 0 && (
            <p className="muted">Start with a question such as “Which licenses expire next month?”</p>
          )}
          {messages.map((message, index) => (
            <article
              className={`assistant-message assistant-message--${message.role}`}
              key={`${index}-${message.role}`}
            >
              <strong>{message.role === "user" ? "You" : "LicenseIQ assistant"}</strong>
              <p>{message.pending ? "Checking verified records..." : message.text}</p>
              {message.data && (
                <details className="assistant-message__data">
                  <summary>Show verified database result</summary>
                  <pre>{JSON.stringify(message.data, null, 2)}</pre>
                </details>
              )}
              {message.verification && <span>{message.verification}</span>}
            </article>
          ))}
          <div ref={transcriptEnd} />
        </div>

        {error && <ErrorState message={error} />}
        <form className="assistant-chat__form" onSubmit={ask}>
          <label className="sr-only" htmlFor="assistant-question">Ask about employees or licenses</label>
          <textarea
            id="assistant-question"
            rows={2}
            maxLength={10000}
            value={question}
            onChange={(event) => setQuestion(event.target.value)}
            placeholder="Ask a read-only employee or license question..."
            disabled={working}
          />
          <button className="button" type="submit" disabled={working || !question.trim()}>
            {working ? "Thinking..." : "Ask"}
          </button>
        </form>
      </section>
    </section>
  );
}
