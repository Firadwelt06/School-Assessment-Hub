const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const path = require("node:path");

process.env.TEACHERS_TABLE = "teachers";
process.env.SESSIONS_TABLE = "sessions";
process.env.SUBMISSIONS_TABLE = "submissions";
process.env.RATE_LIMITS_TABLE = "rate-limits";
process.env.IMAGE_UPLOADS_TABLE = "image-uploads";
process.env.SETTINGS_TABLE = "settings";
process.env.EXAM_RESULTS_TABLE = "exam-results";
process.env.SUBMISSION_IMAGES_BUCKET = "private-images";
delete process.env.SCHOOL_SIGNUP_CODE;
delete process.env.SYNC_TOKEN;

const { handler, handleAwsEvent } = require("../dist/aws.js");

function event(path, method = "GET", extra = {}) {
  return {
    version: "2.0",
    rawPath: path,
    rawQueryString: "",
    headers: { host: "portal.execute-api.us-east-1.amazonaws.com" },
    requestContext: { http: { method, sourceIp: "192.0.2.1" } },
    ...extra,
  };
}

test("AWS HTTP API adapter routes unauthenticated sync calls to token validation", async () => {
  const response = await handler(event("/api/sync/pending"));
  assert.equal(response.statusCode, 401);
  assert.deepEqual(JSON.parse(response.body), { error: "Unauthorized." });
});

test("AWS Lambda context is not mistaken for portal services", async () => {
  const lambdaContext = { awsRequestId: "test-request-id" };
  const response = await handler(event("/api/sync/pending"), lambdaContext);
  assert.equal(response.statusCode, 401);
  assert.deepEqual(JSON.parse(response.body), { error: "Unauthorized." });
});

test("AWS HTTP API adapter serves branded teacher registration metadata", async () => {
  const response = await handleAwsEvent(event("/register"), {
    store: {
      getBranding: async () => ({ school_name: "North School", logo_present: true }),
    },
  });
  assert.equal(response.statusCode, 200);
  assert.match(response.headers["content-type"], /text\/html/);
  assert.match(response.body, /Create teacher account/);
  assert.match(response.body, /<title>Create teacher account · North School<\/title>/);
  assert.match(response.body, /property="og:image" content="https:\/\/portal\.execute-api\.us-east-1\.amazonaws\.com\/brand\/logo"/);
  assert.equal(response.isBase64Encoded, false);
});

test("portal URL serves the branded sign-in page with HTTPS preview image metadata", async () => {
  const response = await handleAwsEvent(event("/"), {
    store: {
      getBranding: async () => ({ school_name: "North School", logo_present: true }),
      findTeacherForSession: async () => null,
    },
  });
  assert.equal(response.statusCode, 200);
  assert.match(response.body, /Teacher sign in/);
  assert.match(response.body, /property="og:description"/);
  assert.match(response.body, /property="og:image:secure_url" content="https:\/\/portal\.execute-api\.us-east-1\.amazonaws\.com\/brand\/logo"/);
  assert.equal(response.headers.location, undefined);
});

test("AWS HTTP API adapter serves only the fixed public school logo route", async () => {
  const logo = Uint8Array.from([137, 80, 78, 71, 13, 10, 26, 10]);
  const response = await handleAwsEvent(event("/brand/logo"), {
    store: {
      getBranding: async () => ({ school_name: "North School", logo_present: true }),
    },
    images: {
      get: async (key) => {
        assert.equal(key, "school-branding/logo");
        return { data: logo, contentType: "image/png" };
      },
    },
  });
  assert.equal(response.statusCode, 200);
  assert.equal(response.headers["content-type"], "image/png");
  assert.equal(response.isBase64Encoded, true);
  assert.deepEqual(Buffer.from(response.body, "base64"), Buffer.from(logo));
});

test("branding sync validates the token and stores a private logo object", async () => {
  const stored = {};
  const logo = Uint8Array.from([137, 80, 78, 71, 13, 10, 26, 10]);
  const token = "private-test-sync-token-value-longer-than-32-characters";
  const response = await handleAwsEvent(event("/api/sync/branding", "POST", {
    headers: {
      host: "portal.execute-api.us-east-1.amazonaws.com",
      authorization: `Bearer ${token}`,
      "content-type": "application/json",
    },
    body: JSON.stringify({
      school_name: "North School",
      logo_content_type: "image/png",
      logo_base64: Buffer.from(logo).toString("base64"),
    }),
  }), {
    SYNC_TOKEN: token,
    store: {
      saveBranding: async (branding) => { stored.branding = branding; },
    },
    images: {
      put: async (key, data, contentType) => { stored.image = { key, data, contentType }; },
      delete: async () => assert.fail("Logo should not be deleted."),
    },
  });
  assert.equal(response.statusCode, 200);
  assert.deepEqual(JSON.parse(response.body), { ok: true });
  assert.deepEqual(stored.branding, { school_name: "North School", logo_present: true });
  assert.equal(stored.image.key, "school-branding/logo");
  assert.equal(stored.image.contentType, "image/png");
  assert.deepEqual(Buffer.from(stored.image.data), Buffer.from(logo));
});

test("AWS HTTP API adapter requires a teacher session before preparing image uploads", async () => {
  const response = await handler(event("/api/image-upload", "POST", {
    headers: {
      host: "portal.execute-api.us-east-1.amazonaws.com",
      origin: "https://portal.execute-api.us-east-1.amazonaws.com",
      "content-type": "application/json",
    },
    body: JSON.stringify({ content_type: "image/png", size: 32 }),
  }));
  assert.equal(response.statusCode, 401);
  assert.deepEqual(JSON.parse(response.body), { error: "Sign in again before uploading an image." });
});

test("AWS portal exposes a downloadable no-image batch template", async () => {
  const response = await handler(event("/batch-template.json"));
  assert.equal(response.statusCode, 200);
  assert.match(response.headers["content-type"], /application\/json/);
  assert.match(response.headers["content-disposition"], /teacher-question-batch-template\.json/);
  assert.equal(JSON.parse(response.body).questions.length, 1);
});

test("online review dashboard requires its separate administrator session", async () => {
  const response = await handler(event("/admin"));
  assert.equal(response.statusCode, 303);
  assert.equal(response.headers.location, "/admin/login");
});

test("online review dashboard lets administrators select pending questions for batch approval", async () => {
  const response = await handleAwsEvent(event("/admin", "GET", {
    headers: {
      host: "portal.execute-api.us-east-1.amazonaws.com",
      cookie: "portal_admin_session=test-admin-session",
    },
  }), {
    store: {
      findAdminForSession: async () => ({ username: "school.admin", full_name: "School Administrator" }),
      getBranding: async () => ({ school_name: "North School", logo_present: false }),
      listAdminSubmissions: async () => [{
        id: "123e4567-e89b-12d3-a456-426614174000",
        subject: "Science",
        topic: "Plants",
        teacher_name: "Ada Teacher",
        teacher_username: "ada.teacher",
        class_name: "Class 1",
        submitted_at: "2026-10-20T12:00:00",
        status: "pending",
        stem: "Which part absorbs water?",
        option_a: "Leaf",
        option_b: "Root",
        option_c: "Flower",
        option_d: "Stem",
        correct_option: "B",
        difficulty: "easy",
        explanation: "",
        standard: "",
        feedback: "",
        image_key: null,
      }],
    },
    images: { getAllowedImageSource: () => null },
  });

  assert.equal(response.statusCode, 200);
  assert.match(response.body, /id="batch-approve-form"/);
  assert.match(response.body, /name="submission_ids"/);
  assert.match(response.body, /form="batch-approve-form"/);
  assert.match(response.body, /View student results/);
});

test("online portal administrators can view synced student results", async () => {
  const results = [{
    id: "result-1",
    student_name: "Student One",
    student_username: "student.one",
    class_name: "Class 1",
    title: "Term Test",
    subject: "Science",
    exam_type: "quiz",
    score: 8,
    total: 10,
    submitted_at: "2026-10-20T12:00:00",
  }];
  let requestedResults = false;
  const response = await handleAwsEvent(event("/admin/results", "GET", {
    headers: {
      host: "portal.execute-api.us-east-1.amazonaws.com",
      cookie: "portal_admin_session=test-admin-session",
    },
  }), {
    store: {
      findAdminForSession: async () => ({ username: "school.admin", full_name: "School Administrator" }),
      getBranding: async () => ({ school_name: "North School", logo_present: false }),
      listAdminResults: async () => {
        requestedResults = true;
        return results;
      },
    },
  });

  assert.equal(response.statusCode, 200);
  assert.equal(requestedResults, true);
  assert.match(response.body, /Student One/);
  assert.match(response.body, /Term Test/);
  assert.match(response.body, /80\.0%/);
  assert.match(response.body, /Back to question review/);
});

test("online portal administrators can batch approve selected questions", async () => {
  const approved = [];
  const submissionIds = [
    "123e4567-e89b-12d3-a456-426614174000",
    "123e4567-e89b-12d3-a456-426614174001",
  ];
  const response = await handleAwsEvent(event("/admin/submissions/batch-approve", "POST", {
    headers: {
      host: "portal.execute-api.us-east-1.amazonaws.com",
      origin: "https://portal.execute-api.us-east-1.amazonaws.com",
      cookie: "portal_admin_session=test-admin-session",
      "content-type": "application/x-www-form-urlencoded",
    },
    body: submissionIds.map((id) => `submission_ids=${id}`).join("&"),
  }), {
    store: {
      findAdminForSession: async () => ({ username: "school.admin", full_name: "School Administrator" }),
      applyDecision: async (id, status, feedback) => {
        approved.push({ id, status, feedback });
        return "updated";
      },
    },
  });

  assert.equal(response.statusCode, 303);
  assert.equal(approved.length, 2);
  assert.ok(approved.every((decision) => decision.status === "approved" && decision.feedback === ""));
  assert.match(response.headers.location, /2%20question/);
});

test("teacher account sync APIs reject requests without the sync token", async () => {
  const response = await handler(event("/api/sync/teachers"));
  assert.equal(response.statusCode, 401);
  assert.deepEqual(JSON.parse(response.body), { error: "Unauthorized." });
});

test("result sync upserts stable attempt ids and replaces rewritten snapshots", async () => {
  const token = "test-sync-token-value-that-is-long-enough-to-pass";
  const sourceId = "123e4567-e89b-12d3-a456-426614174000";
  const stored = new Map();
  const base = {
    id: `${sourceId}:12`,
    student_name: "Student One",
    student_username: "student.one",
    class_name: "Class 1",
    title: "Term Test",
    subject: "Science",
    exam_type: "quiz",
    score: 4,
    total: 10,
    submitted_at: "2026-10-20T12:00:00",
  };
  const store = {
    upsertExamResults: async (results) => results.forEach((result) => stored.set(result.id, result)),
    deleteExamResults: async (ids) => ids.forEach((id) => stored.delete(id)),
  };
  const submit = (result) => handleAwsEvent(event("/api/sync/results", "POST", {
    headers: {
      host: "portal.execute-api.us-east-1.amazonaws.com",
      authorization: `Bearer ${token}`,
      "content-type": "application/json",
    },
    body: JSON.stringify({ source_id: sourceId, results: [result] }),
  }), { SYNC_TOKEN: token, store });

  const first = await submit(base);
  const rewritten = await submit({ ...base, score: 8 });
  assert.equal(first.statusCode, 200);
  assert.equal(rewritten.statusCode, 200);
  assert.equal(JSON.parse(rewritten.body).upserted, 1);
  assert.equal(stored.size, 1);
  assert.equal(stored.get(base.id).score, 8);

  const removed = await handleAwsEvent(event("/api/sync/results/delete", "POST", {
    headers: {
      host: "portal.execute-api.us-east-1.amazonaws.com",
      authorization: `Bearer ${token}`,
      "content-type": "application/json",
    },
    body: JSON.stringify({ source_id: sourceId, ids: [base.id] }),
  }), { SYNC_TOKEN: token, store });
  assert.equal(removed.statusCode, 200);
  assert.equal(JSON.parse(removed.body).deleted, 1);
  assert.equal(stored.size, 0);
});

test("teacher results filters stay inside assigned subject and class scopes", async () => {
  const { webcrypto } = require("node:crypto");
  const token = "teacher-session-token";
  const digest = await webcrypto.subtle.digest("SHA-256", new TextEncoder().encode(token));
  const sessionHash = Buffer.from(digest).toString("hex");
  const result = {
    id: "123e4567-e89b-12d3-a456-426614174000:12",
    student_name: "Student One",
    student_username: "student.one",
    class_name: "Class 1",
    title: "Term Test",
    subject: "Science",
    exam_type: "quiz",
    score: 8,
    total: 10,
    submitted_at: "2026-10-20T12:00:00",
  };
  const results = [
    result,
    { ...result, id: `${result.id}:2`, student_name: "Student Two", subject: "Mathematics", exam_type: "final" },
    { ...result, id: `${result.id}:3`, student_name: "Outside Subject", subject: "History" },
    { ...result, id: `${result.id}:4`, student_name: "Outside Class", class_name: "Class 2" },
  ];
  let requestedScopes;
  const response = await handleAwsEvent(event("/results", "GET", {
    rawQueryString: "subject=Mathematics&exam_type=final",
    headers: {
      host: "portal.execute-api.us-east-1.amazonaws.com",
      cookie: `portal_session=${token}`,
    },
  }), {
    store: {
      findTeacherForSession: async (hash) => hash === sessionHash ? {
        id: "1", username: "ada.teacher", full_name: "Ada Teacher",
        subjects: ["Science", "Mathematics"], classes: ["Class 1"],
      } : null,
      getBranding: async () => ({ school_name: "North School", logo_present: false }),
      listTeacherResults: async (subjects, classes) => {
        requestedScopes = { subjects, classes };
        return results;
      },
    },
  });
  assert.equal(response.statusCode, 200);
  assert.deepEqual(requestedScopes, { subjects: ["Science", "Mathematics"], classes: ["Class 1"] });
  assert.match(response.body, /Student Two/);
  assert.match(response.body, /Mathematics/);
  assert.match(response.body, /final/);
  assert.doesNotMatch(response.body, /Student One|Outside Subject|Outside Class|History/);
});

test("administrator account sync API rejects requests without the sync token", async () => {
  const response = await handler(event("/api/sync/admins"));
  assert.equal(response.statusCode, 401);
  assert.deepEqual(JSON.parse(response.body), { error: "Unauthorized." });
});

test("administrator account sync API returns only directory details", async () => {
  const token = "test-sync-token-value-that-is-long-enough-to-pass";
  const response = await handleAwsEvent(event("/api/sync/admins", "GET", {
    headers: {
      host: "portal.execute-api.us-east-1.amazonaws.com",
      authorization: `Bearer ${token}`,
    },
  }), {
    SYNC_TOKEN: token,
    store: {
      listAdminAccounts: async () => [{
        username: "school.admin",
        full_name: "School Administrator",
        active: true,
      }],
    },
  });
  assert.equal(response.statusCode, 200);
  assert.deepEqual(JSON.parse(response.body), {
    admins: [{
      username: "school.admin",
      full_name: "School Administrator",
      active: true,
    }],
  });
});

test("AWS function role can scan the teacher directory for account sync", () => {
  const template = fs.readFileSync(path.join(__dirname, "..", "template.yaml"), "utf8");
  assert.match(template, /- dynamodb:Scan/);
});
