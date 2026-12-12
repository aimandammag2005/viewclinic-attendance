/* مشوار — واجهة الحضور: تفاعلات خفيفة بدون أي مكتبات خارجية */
(function () {
  "use strict";

  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

  /* ---------- الشريط الجانبي ---------- */
  const sidebar = $("#sidebar");
  const backdrop = $("[data-sidebar-close]");
  const closeSidebar = () => {
    if (sidebar) sidebar.classList.remove("open");
    if (backdrop) backdrop.classList.remove("open");
  };
  $$("[data-sidebar-toggle]").forEach((btn) =>
    btn.addEventListener("click", () => {
      if (sidebar) sidebar.classList.toggle("open");
      if (backdrop) backdrop.classList.toggle("open");
    })
  );
  if (backdrop) backdrop.addEventListener("click", closeSidebar);
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      closeSidebar();
      $$("[data-user-dropdown].open").forEach((d) => d.classList.remove("open"));
    }
  });

  /* ---------- قائمة المستخدم ---------- */
  const userMenuBtn = $("[data-user-menu]");
  const userDropdown = $("[data-user-dropdown]");
  if (userMenuBtn && userDropdown) {
    userMenuBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      userDropdown.classList.toggle("open");
    });
    document.addEventListener("click", (e) => {
      if (!userDropdown.contains(e.target) && !userMenuBtn.contains(e.target)) {
        userDropdown.classList.remove("open");
      }
    });
  }

  /* ---------- إغلاق التنبيهات ---------- */
  const dismissFlash = (el) => {
    el.classList.add("flash-out");
    window.setTimeout(() => el.remove(), 240);
  };
  $$("[data-flash-close]").forEach((btn) =>
    btn.addEventListener("click", () => {
      const flash = btn.closest("[data-flash]");
      if (flash) dismissFlash(flash);
    })
  );
  $$("[data-flash]").forEach((el) => {
    window.setTimeout(() => {
      if (document.body.contains(el)) dismissFlash(el);
    }, 8000);
  });

  /* ---------- الساعة الحية ---------- */
  const pad = (n) => String(n).padStart(2, "0");
  const tick = () => {
    const now = new Date();
    const text = `${pad(now.getHours())}:${pad(now.getMinutes())}:${pad(now.getSeconds())}`;
    $$("[data-live-clock]").forEach((el) => {
      if (el.dataset.timeOnly === "1") {
        el.textContent = `${pad(now.getHours())}:${pad(now.getMinutes())}`;
      } else {
        el.textContent = text;
      }
    });
  };
  if ($("[data-live-clock]")) {
    tick();
    window.setInterval(tick, 1000);
  }

  /* ---------- إظهار كلمة المرور ---------- */
  $$("[data-toggle-password]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const input = $(btn.getAttribute("data-toggle-password"));
      if (!input) return;
      const show = input.type === "password";
      input.type = show ? "text" : "password";
      btn.setAttribute("aria-label", show ? "إخفاء كلمة المرور" : "إظهار كلمة المرور");
    });
  });
  $$("[data-password-toggle]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const input = btn.closest(".password-field")?.querySelector("input");
      if (!input) return;
      input.type = input.type === "password" ? "text" : "password";
    });
  });

  /* ---------- تعبئة الحسابات التجريبية ---------- */
  $$("[data-demo-user]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const username = $("#username");
      const password = $("#password");
      if (username) username.value = btn.getAttribute("data-demo-user") || "";
      if (password) password.value = btn.getAttribute("data-demo-pass") || "";
      $$(".demo-chip").forEach((chip) => chip.classList.remove("active"));
      btn.classList.add("active");
      if (password) {
        password.focus();
        password.type = "text";
        window.setTimeout(() => (password.type = "password"), 1400);
      }
    });
  });
  const forgot = $("[data-forgot-password]");
  if (forgot) {
    forgot.addEventListener("click", (e) => {
      e.preventDefault();
      window.alert("لإعادة تعيين كلمة المرور تواصل مع مدير النظام أو الموارد البشرية.");
    });
  }

  /* ---------- الكاميرا والتحقق بالوجه ---------- */
  const streams = new WeakMap();

  const stopCamera = (scope) => {
    const video = $("[data-camera]", scope);
    const stream = video ? streams.get(video) : null;
    if (stream) {
      stream.getTracks().forEach((t) => t.stop());
      streams.delete(video);
    }
    if (video) {
      video.srcObject = null;
      video.classList.remove("live");
    }
    const placeholder = $("[data-camera-placeholder]", scope);
    if (placeholder) placeholder.classList.remove("hidden");
    const status = $("[data-face-status]", scope);
    if (status) {
      status.className = "face-status";
      status.textContent = "";
    }
  };

  const setStatus = (scope, message, tone) => {
    const status = $("[data-face-status]", scope);
    if (!status) return;
    status.className = "face-status" + (tone ? " " + tone : "");
    status.textContent = message;
  };

  const hashText = async (text) => {
    if (window.crypto?.subtle && window.TextEncoder) {
      const bytes = new TextEncoder().encode(text);
      const digest = await window.crypto.subtle.digest("SHA-256", bytes);
      return Array.from(new Uint8Array(digest))
        .map((b) => b.toString(16).padStart(2, "0"))
        .join("");
    }
    let hash = 0;
    for (let i = 0; i < text.length; i += 1) {
      hash = (hash * 31 + text.charCodeAt(i)) | 0;
    }
    return "fallback_" + Math.abs(hash).toString(16);
  };

  const drawFrame = (scope) => {
    const video = $("[data-camera]", scope);
    if (!video || !video.srcObject || video.readyState < 2) return null;
    const canvas = document.createElement("canvas");
    canvas.width = 320;
    canvas.height = 240;
    const ctx = canvas.getContext("2d");
    ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
    return canvas.toDataURL("image/jpeg", 0.82);
  };

  const captureFrames = async (scope, count = 3, gap = 450) => {
    const frames = [];
    for (let i = 0; i < count; i += 1) {
      const frame = drawFrame(scope);
      if (!frame) return null;
      frames.push(frame);
      if (i < count - 1) {
        await new Promise((resolve) => window.setTimeout(resolve, gap));
      }
    }
    return { frames, hash: await hashText(frames.join("|")) };
  };

  const startCamera = async (scope) => {
    const video = $("[data-camera]", scope);
    if (!video) return;
    if (!navigator.mediaDevices?.getUserMedia) {
      setStatus(scope, "المتصفح لا يدعم الكاميرا. استخدم رمز PIN أو التسجيل عبر الحساب.", "danger");
      return;
    }
    try {
      setStatus(scope, "جارٍ تشغيل الكاميرا...", "");
      const stream = await navigator.mediaDevices.getUserMedia({
        video: { facingMode: "user", width: { ideal: 640 }, height: { ideal: 480 } },
        audio: false,
      });
      streams.set(video, stream);
      video.srcObject = stream;
      await video.play().catch(() => {});
      video.classList.add("live");
      $("[data-camera-placeholder]", scope)?.classList.add("hidden");
      setStatus(scope, "الكاميرا جاهزة. وجّه وجهك نحو الإطار ثم اضغط زر التحقق.", "success");
    } catch (err) {
      setStatus(scope, "تعذر تشغيل الكاميرا. امنح الإذن أو استخدم المسار البديل (PIN).", "danger");
      stopCamera(scope);
    }
  };

  $$("[data-camera-start]").forEach((btn) =>
    btn.addEventListener("click", () => startCamera(btn.closest("[data-method-panel], form, .face-box") || document))
  );
  $$("[data-camera-stop]").forEach((btn) =>
    btn.addEventListener("click", () => stopCamera(btn.closest("[data-method-panel], form, .face-box") || document))
  );

  /* ---------- تبويبات طريقة التحقق ---------- */
  const activateMethod = (name, source) => {
    $$("[data-method-tab]").forEach((tab) => {
      tab.classList.toggle("active", tab.getAttribute("data-method-tab") === name);
    });
    const panels = $$("[data-method-panel]");
    panels.forEach((panel) => {
      const active = panel.getAttribute("data-method-panel") === name;
      panel.hidden = !active;
      if (!active) stopCamera(panel);
    });
    $$("form[data-punch-form]").forEach((form) => {
      const active = form.getAttribute("data-method") === name;
      form.hidden = !active;
      if (!active) stopCamera(form);
    });
    const methodInput = $("[data-kiosk-method]");
    if (methodInput) methodInput.value = name === "face" ? "face" : "pin";
    const scope = source?.closest("form") || document;
    if (name === "face") {
      const panel = $('[data-method-panel="face"]', scope) || document;
      if (!$("[data-camera]", panel)?.srcObject) setStatus(panel, "اضغط «تشغيل الكاميرا» ثم أكّد فحص الحيوية.", "");
    }
  };
  $$("[data-method-tab]").forEach((tab) =>
    tab.addEventListener("click", () => activateMethod(tab.getAttribute("data-method-tab"), tab))
  );

  const altPunch = $("[data-alt-punch]");
  if (altPunch) {
    altPunch.addEventListener("click", () => {
      activateMethod("web", altPunch);
      $('form[data-method="web"] button[type="submit"]')?.focus();
    });
  }

  /* ---------- التحقق بالوجه قبل الإرسال ---------- */
  $$("[data-face-submit]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const form = btn.closest("form");
      if (!form) return;
      const framesInput = form.querySelector("[data-face-frames]");
      const hashInput = form.querySelector("[data-frame-hash]");
      const video = form.querySelector("[data-camera]");
      if (!video || !video.srcObject) {
        setStatus(form, "شغّل الكاميرا أولاً لالتقاط إطارات التحقق.", "danger");
        return;
      }
      btn.disabled = true;
      const original = btn.textContent;
      btn.textContent = "جارٍ التحقق...";
      try {
        setStatus(form, "حرّك رأسك قليلاً... جارٍ فحص الحيوية ومطابقة الوجه.", "");
        const result = await captureFrames(form, 3, 450);
        if (!result) {
          setStatus(form, "تعذر التقاط الإطارات. انتظر لحظة ثم أعد المحاولة.", "danger");
          return;
        }
        if (framesInput) framesInput.value = JSON.stringify(result.frames);
        if (hashInput) hashInput.value = result.hash;
        setStatus(form, "تم التقاط ٣ إطارات. جارٍ التحقق من الوجه...", "success");
        form.submit();
      } catch (err) {
        setStatus(form, "حدث خطأ أثناء التحقق. استخدم المسار البديل.", "danger");
      } finally {
        btn.disabled = false;
        btn.textContent = original;
      }
    });
  });

  /* ---------- تسجيل قالب الوجه (الموظف أو الموارد البشرية) ---------- */
  $$("[data-face-enroll]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const form = btn.closest("form");
      if (!form) return;
      const consent = form.querySelector('input[name="consent"]');
      const video = form.querySelector("[data-camera]");
      if (consent && !consent.checked) {
        setStatus(form, "يجب تأكيد الموافقة الصريحة قبل تسجيل قالب الوجه.", "danger");
        consent.focus();
        return;
      }
      if (!video || !video.srcObject) {
        setStatus(form, "شغّل الكاميرا أولاً لالتقاط قالب الوجه.", "danger");
        return;
      }
      const framesInput = form.querySelector("[data-face-frames]");
      const hashInput = form.querySelector("[data-frame-hash]");
      btn.disabled = true;
      const original = btn.textContent;
      btn.textContent = "جارٍ الالتقاط...";
      try {
        setStatus(form, "انظر للكاميرا وحرّك رأسك قليلاً... يتم أخذ ٣ إطارات.", "");
        const result = await captureFrames(form, 3, 650);
        if (!result) {
          setStatus(form, "تعذر التقاط الإطارات. انتظر لحظة ثم أعد المحاولة.", "danger");
          return;
        }
        if (framesInput) framesInput.value = JSON.stringify(result.frames);
        if (hashInput) hashInput.value = result.hash;
        setStatus(form, "تم الالتقاط. جارٍ بناء القالب وحفظه...", "success");
        form.submit();
      } catch (err) {
        setStatus(form, "حدث خطأ أثناء الالتقاط. أعد المحاولة.", "danger");
      } finally {
        btn.disabled = false;
        btn.textContent = original;
      }
    });
  });

  /* ---------- الكيوسك: التقاط إطارات الوجه قبل إرسال النموذج ---------- */
  const kioskForm = $("[data-kiosk-form]");
  if (kioskForm) {
    kioskForm.addEventListener("submit", async (event) => {
      const method = $("[data-kiosk-method]", kioskForm)?.value;
      if (method !== "face" || kioskForm.dataset.faceCaptured === "1") return;
      event.preventDefault();
      const video = $("[data-camera]", kioskForm);
      if (!video || !video.srcObject) {
        setStatus(kioskForm, "شغّل الكاميرا أولاً ثم أعد المحاولة.", "danger");
        return;
      }
      const framesInput = $("[data-face-frames]", kioskForm);
      const hashInput = $("[data-frame-hash]", kioskForm);
      const submitBtn = $(".kiosk-submit", kioskForm);
      if (submitBtn) submitBtn.disabled = true;
      try {
        setStatus(kioskForm, "حرّك رأسك قليلاً... جارٍ فحص الحيوية ومطابقة الوجه.", "");
        const result = await captureFrames(kioskForm, 3, 450);
        if (!result) {
          setStatus(kioskForm, "تعذر التقاط الإطارات. أعد المحاولة.", "danger");
          return;
        }
        if (framesInput) framesInput.value = JSON.stringify(result.frames);
        if (hashInput) hashInput.value = result.hash;
        kioskForm.dataset.faceCaptured = "1";
        setStatus(kioskForm, "تم الالتقاط. جارٍ التحقق...", "success");
        if (kioskForm.requestSubmit) kioskForm.requestSubmit();
        else kioskForm.submit();
      } catch (err) {
        setStatus(kioskForm, "حدث خطأ أثناء التحقق. استخدم رمز PIN.", "danger");
      } finally {
        if (submitBtn) submitBtn.disabled = false;
      }
    });
  }

  /* ---------- ملء وقت العميل (للتشخيص فقط، الخادم هو المرجع) ---------- */
  $$("form[data-punch-form], [data-kiosk-form]").forEach((form) => {
    form.addEventListener("submit", () => {
      const input = form.querySelector('input[name="client_time"]');
      if (input) input.value = new Date().toISOString();
    });
  });

  /* ---------- نوع طلب التصحيح ---------- */
  const correctionType = $("[data-correction-type]");
  if (correctionType) {
    const sync = () => {
      const value = correctionType.value;
      const inField = $("[data-in-field]");
      const outField = $("[data-out-field]");
      if (inField) inField.hidden = value === "missing_out";
      if (outField) outField.hidden = value === "missing_in";
    };
    correctionType.addEventListener("change", sync);
    sync();
  }

  /* ---------- إيقاف الكاميرا عند مغادرة الصفحة ---------- */
  window.addEventListener("pagehide", () => {
    $$("[data-camera]").forEach((video) => {
      const stream = streams.get(video);
      if (stream) stream.getTracks().forEach((t) => t.stop());
    });
  });
})();
