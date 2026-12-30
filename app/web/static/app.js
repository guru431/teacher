// Единственный скрипт проекта. Нужен ровно для того, что разметкой не делается:
// записать голос микрофоном, показать список прикреплённого и дать снять
// лишнее, показать книгу во встроенном окне там, где оно работает. Всё
// остальное на страницах — обычные формы, и таким остаётся.
//
// Загружается отдельным файлом, а не inline: политика страниц
// `default-src 'self'` разрешает скрипт со своего адреса и запрещает
// встроенный — так внедрённый в разметку код остаётся неисполнимым.
//
// Прогрессивное улучшение: без скрипта форма работает как обычная —
// выбор файла, отправка, разбор.
(function () {
  "use strict";

  var study = document.querySelector("[data-study-session]");
  var pendingForms = new Map();
  var busyButtons = [];
  window.addEventListener("pageshow", function () {
    pendingForms.clear();
    busyButtons.forEach(function (saved) {
      saved.button.disabled = false;
      if (saved.label !== null) saved.button.textContent = saved.label;
    });
    busyButtons.length = 0;
    if (study) {
      ["[data-study-status]", "[data-study-recover]"].forEach(function (selector) {
        var element = study.querySelector(selector);
        if (element) element.hidden = true;
      });
    }
  });
  if (study) {
    var studyKey = "teacher-study:" + study.getAttribute("data-study-session");
    var draftKey = studyKey + ":draft";
    var revision = study.getAttribute("data-revision");
    var controls = study.querySelector(".study-controls");
    var toggle = study.querySelector("[data-study-toggle]");
    var field = study.querySelector('textarea[name="note"]');
    var practiceReturn = study.querySelector("[data-practice-return]");
    function readStudy(key) { try { return window.sessionStorage.getItem(key); } catch (_) { return null; } }
    function saveStudy(key, value) { try { window.sessionStorage.setItem(key, value); } catch (_) { /* Хранилище может быть запрещено. */ } }
    function setStudy(on) {
      study.classList.toggle("study-mode", on);
      toggle.setAttribute("aria-pressed", String(on));
      toggle.textContent = on ? "Обычный вид" : "Заниматься";
      ["task", "history", "practice"].forEach(function (part) {
        var button = study.querySelector("[data-study-" + part + "]");
        if (button) button.hidden = !on;
      });
      saveStudy(studyKey, on ? "on" : "off");
      var last = study.querySelector("#latest-message");
      if (on && last && !practiceReturn) last.scrollIntoView({ block: "center" });
    }
    controls.hidden = false;
    if (practiceReturn) {
      study.classList.add("study-practice-open");
      var practiceToggle = study.querySelector("[data-study-practice]");
      if (practiceToggle) practiceToggle.setAttribute("aria-expanded", "true");
    }
    setStudy(readStudy(studyKey) === "on");
    toggle.addEventListener("click", function () { setStudy(!study.classList.contains("study-mode")); });
    ["task", "history", "practice"].forEach(function (part) {
      var button = study.querySelector("[data-study-" + part + "]");
      if (!button) return;
      button.addEventListener("click", function () {
        var open = study.classList.toggle("study-" + part + "-open");
        button.setAttribute("aria-expanded", String(open));
      });
    });
    if (field) {
      try {
        var draft = JSON.parse(readStudy(draftKey) || "null");
        if (draft && draft.revision === revision && typeof draft.text === "string") field.value = draft.text;
      } catch (_) { /* Повреждённый черновик не мешает ответить. */ }
      field.addEventListener("input", function () {
        saveStudy(draftKey, JSON.stringify({ text: field.value, revision: revision }));
      });
      field.autofocus = false;
    }
    if (practiceReturn) practiceReturn.focus();
    study.querySelectorAll("form[data-busy]").forEach(function (form) {
      form.addEventListener("submit", function (event) {
        window.setTimeout(function () {
          if (event.defaultPrevented) return;
          var status = study.querySelector("[data-study-status]");
          var recover = study.querySelector("[data-study-recover]");
          if (status) {
            status.hidden = false;
            status.textContent = form.getAttribute("data-busy");
            if (recover) status.textContent += " Можно открыть сохранённый разбор, не отправляя ответ повторно.";
          }
          if (recover) recover.hidden = false;
        }, 0);
      });
    });
  }

  var origin = document.querySelector("[data-ask-chapter]");
  var book = document.querySelector('.composer-form select[name="book_id"]');
  var subject = document.querySelector('.composer-form select[name="subject_id"]');
  if (book && subject) {
    var forgetChapter = function () {
      if (origin && !origin.hidden) {
        origin.hidden = true;
        var form = book.form;
        form.elements.chapter_id.checked = false;
        form.elements.place.value = "";
      }
    };
    book.addEventListener("change", function () {
      forgetChapter();
      var chosen = book.options[book.selectedIndex].getAttribute("data-subject");
      if (chosen) subject.value = chosen;
    });
    subject.addEventListener("change", function () {
      forgetChapter();
      if (book.options[book.selectedIndex].getAttribute("data-subject") !== subject.value) book.value = "";
    });
  }

  // --- «вернуться и исправить» -------------------------------------------
  // Отдельная страница ошибки сообщает, что не так, но теряет заполненное:
  // длинное условие задачи и выбранные файлы приходилось набирать заново.
  // «Назад» браузера восстанавливает форму как она была, и пароли при этом
  // никуда не копируются — значения остаются в браузере, а не в HTML.
  var back = document.querySelector("[data-go-back]");
  if (back && window.history.length > 1) {
    back.hidden = false;
    back.addEventListener("click", function () {
      window.history.back();
    });
  }

  // --- «идёт работа» ------------------------------------------------------
  // Распознавание снимка и подсказка занимают до полутора минут, и всё это
  // время экран не менялся: ребёнок жал кнопку ещё раз. Повторную отправку
  // это не «чинит» — однократность держит сервер, — но показывает, что
  // нажатие принято, и убирает лишние попытки.
  Array.prototype.forEach.call(
    document.querySelectorAll("form[data-busy]"),
    function (waiting) {
      waiting.addEventListener("submit", function (event) {
        // Нажатая кнопка, а не первая в форме: у поля ответа их две
        // (`formaction`), и «идёт работа» появлялось не на той, что нажали.
        var previous = pendingForms.get(waiting);
        if (previous && !previous.defaultPrevented) {
          event.preventDefault();
          return;
        }
        var button =
          event.submitter ||
          waiting.querySelector('button[type="submit"], button:not([type])');
        if (!button || button.disabled) return;
        var said = waiting.getAttribute("data-busy");
        // Кнопку блокируем ПОСЛЕ отправки: disabled в момент submit убирает
        // её значение из тела запроса, а на нём держится выбор действия.
        pendingForms.set(waiting, event);
        window.setTimeout(function () {
          // И только если отправка состоялась. Запись голоса отменяет её
          // своим `preventDefault`, пока ждёт разрешения на микрофон, а
          // кнопка всё равно гасла: на экране висело «Читаю и готовлю
          // разбор…» при неотправленной форме, и вернуть её было нечем —
          // ни разрешение, ни отказ на неё уже не влияли. К моменту таймера
          // все обработчики отработали, поэтому флаг здесь окончательный.
          if (pendingForms.get(waiting) !== event) return;
          if (event.defaultPrevented) {
            pendingForms.delete(waiting);
            return;
          }
          Array.prototype.forEach.call(waiting.elements, function (control) {
            if ((control.type !== "submit" && control.type !== "image") || control.disabled) return;
            busyButtons.push({ button: control, label: control === button ? control.textContent : null });
            control.disabled = true;
          });
          button.textContent = said;
        }, 0);
      });
    }
  );

  document.querySelectorAll("[data-show-file]").forEach(function (input) {
    var fileName = input.parentNode.querySelector("[data-file-name]");
    input.addEventListener("change", function () {
      fileName.textContent = input.files.length ? input.files[0].name : "";
    });
  });

  if (window.speechSynthesis && window.SpeechSynthesisUtterance) {
    var speech = window.speechSynthesis;
    var speakButtons = document.querySelectorAll("[data-speak]");
    var playing = null;
    var activeSpeech = null;
    function stopSpeech() {
      if (playing) playing.textContent = "Прочитать вслух";
      playing = null;
      activeSpeech = null;
      speech.cancel();
    }
    function russianVoice() {
      return speech.getVoices().find(function (voice) {
        return voice.localService && /^ru(?:-|$)/i.test(voice.lang);
      });
    }
    function showSpeakButtons() {
      var available = !!russianVoice();
      speakButtons.forEach(function (button) { button.hidden = !available; });
    }
    speakButtons.forEach(function (button) {
      button.addEventListener("click", function () {
        var same = playing === button;
        stopSpeech();
        var voice = russianVoice();
        if (same || !voice) return;
        var utterance = new window.SpeechSynthesisUtterance(button.previousElementSibling.textContent);
        utterance.voice = voice;
        utterance.lang = voice.lang;
        function resetLabel() {
          if (activeSpeech === utterance) stopSpeech();
        }
        utterance.onend = resetLabel;
        utterance.onerror = resetLabel;
        playing = button;
        activeSpeech = utterance;
        button.textContent = "Остановить чтение";
        speech.speak(utterance);
      });
    });
    speech.addEventListener("voiceschanged", showSpeakButtons);
    window.addEventListener("pagehide", stopSpeech);
    showSpeakButtons();
  }

  // --- книга рядом с оглавлением ------------------------------------------
  // Кадр заводится здесь, а не разметкой: планшет и телефон PDF в кадре
  // показывают плохо или никак, и кадр в разметке тянул бы книгу зря.
  // `pdfViewerEnabled` — браузер показывает PDF сам; `pointer: fine` — мышь,
  // а не палец. Остальным остаётся вкладка «Открыть книгу».
  var viewer = document.querySelector("[data-book-frame]");
  if (viewer && navigator.pdfViewerEnabled && window.matchMedia("(pointer: fine)").matches) {
    var fileUrl = viewer.getAttribute("data-book-frame");
    var frame = document.createElement("iframe");
    frame.src = fileUrl;
    frame.title = viewer.getAttribute("data-book-title");
    viewer.appendChild(frame);
    viewer.hidden = false;
    viewer.parentNode.classList.add("has-viewer");
    viewer.parentNode.querySelectorAll("[data-pdf-page]").forEach(function (button) {
      button.hidden = false;
      button.addEventListener("click", function () {
        var next = document.createElement("iframe");
        next.title = frame.title;
        next.src = fileUrl + "#page=" + button.getAttribute("data-pdf-page");
        viewer.replaceChild(next, frame);
        frame = next;
      });
    });
  }

  var form = document.querySelector("[data-recorder]");
  if (!form) return;

  var inputs = Array.prototype.slice.call(form.querySelectorAll("[data-files]"));
  var list = form.querySelector("[data-attachments]");
  var startButton = form.querySelector("[data-record-start]");
  var stopButton = form.querySelector("[data-record-stop]");
  var status = form.querySelector("[data-record-status]");
  var fallback = form.querySelector("[data-record-fallback]");
  var note = form.querySelector("[data-attachments-note]");
  var dictation = form.getAttribute("data-dictation");
  var selectedFiles = new Map();

  // Пределы приходят разметкой, а не переписываются здесь числами: сервер всё
  // равно проверяет их сам, и два разных значения расходились бы молча.
  var maxFiles = parseInt(form.getAttribute("data-max-files"), 10) || 0;
  var maxBytes = parseInt(form.getAttribute("data-max-bytes"), 10) || 0;
  // Дольше этого запись не идёт: у службы диктовки есть предел ожидания, и длинная
  // запись всё равно не помещается в отведённое запросу.
  var maxSeconds = parseInt(form.getAttribute("data-max-seconds"), 10) || 180;

  function say(text) {
    if (status) status.textContent = text || "";
  }

  // --- список прикреплённого --------------------------------------------
  // Файлы лежат в нескольких input (скрепка, камера, микрофон), и каждый
  // хранит свой набор. Список собирается по всем — ребёнок должен видеть,
  // что именно уедет, одним перечнем.
  function refresh() {
    inputs.forEach(function (input) {
      selectedFiles.set(input, Array.prototype.slice.call(input.files || []));
    });
    if (recorded && !Array.prototype.some.call(voiceInput.files || [], isRecorded)) {
      recorded = null;
      dropPreview();
      say("");
    }
    if (!list) return;
    list.textContent = "";
    var total = 0;
    var bytes = 0;

    inputs.forEach(function (input) {
      Array.prototype.forEach.call(input.files || [], function (file) {
        total += 1;
        bytes += file.size || 0;
        var item = document.createElement("li");
        item.textContent = file.name;

        var drop = document.createElement("button");
        drop.type = "button";
        drop.className = "drop";
        drop.textContent = "×";
        drop.title = "Убрать " + file.name;
        drop.addEventListener("click", function () {
          remove(input, file);
        });

        item.appendChild(drop);
        list.appendChild(item);
      });
    });

    list.hidden = total === 0;
    warn(total, bytes);
  }

  // Перебор по числу или по весу виден до отправки, а не после того, как
  // ребёнок дождался загрузки и получил отказ. Проверку это не заменяет:
  // серверная остаётся обязательной, форму отправляет кто угодно и чем угодно.
  function warn(total, bytes) {
    if (!note) return;
    var trouble = "";
    if (maxFiles && total > maxFiles) {
      trouble = "Файлов " + total + ", а за раз можно " + maxFiles + ".";
    } else if (maxBytes && bytes > maxBytes) {
      trouble =
        "Вместе файлы весят " +
        Math.round(bytes / (1024 * 1024)) +
        " МБ, а можно до " +
        Math.round(maxBytes / (1024 * 1024)) +
        " МБ.";
    }
    note.textContent = trouble;
    note.hidden = !trouble;
  }

  // Убрать один файл: FileList только для чтения, поэтому набор собирается
  // заново без ненужного. Старый браузер собрать его не даёт (`new
  // DataTransfer()` бросает исключение) — тогда весь выбор можно очистить
  // только при единственном файле, остальные вложения сохраняем.
  function remove(input, selected) {
    var files = Array.prototype.slice.call(input.files || []);
    var index = files.indexOf(selected);
    // FileList может вернуть другую обёртку File для того же файла.
    if (index < 0) {
      files.some(function (file, position) {
        if (file.name === selected.name && file.size === selected.size &&
            file.lastModified === selected.lastModified) {
          index = position;
          return true;
        }
        return false;
      });
    }
    if (index < 0) {
      refresh();
      return;
    }
    try {
      var carrier = new DataTransfer();
      files.forEach(function (file, position) {
        if (position !== index) carrier.items.add(file);
      });
      input.files = carrier.files;
    } catch (error) {
      if (files.length > 1) {
        refresh();
        say("Браузер не умеет убирать один файл из набора. Выберите нужные файлы заново.");
        return;
      }
      input.value = "";
    }
    refresh();
    say("");
  }

  inputs.forEach(function (input) {
    input.addEventListener("change", function () {
      var added = Array.prototype.slice.call(input.files || []);
      var previous = selectedFiles.get(input);
      if (previous.length) {
        try {
          var carrier = new DataTransfer();
          previous.concat(added).forEach(function (file) { carrier.items.add(file); });
          input.files = carrier.files;
        } catch (_) {
          say("В этом браузере новый выбор заменяет прежний.");
        }
      }
      refresh();
    });
  });
  refresh();

  // --- запись голоса микрофоном -----------------------------------------
  var canRecord = window.MediaRecorder
    && navigator.mediaDevices
    && navigator.mediaDevices.getUserMedia
    && (dictation || window.DataTransfer);

  if (!canRecord || !startButton) {
    // Старый браузер или незащищённое соединение: остаётся выбор файла.
    return;
  }

  var voiceInput = fallback ? fallback.querySelector("[data-files]") : null;
  if (!voiceInput && !dictation) return;

  if (fallback) fallback.hidden = true;
  startButton.hidden = false;

  var recorder = null;
  var microphone = null;
  var recordingId = 0;
  var dictationRequest = null;
  var startedAt = 0;
  var ticker = null;
  var preview = null;
  var previewUrl = null;
  // Три состояния, а не «идёт запись / не идёт». Разрешения микрофона можно
  // ждать секундами, и всё это время прежний код показывал кнопку «записать»
  // активной: второе нажатие открывало второй запрос и вторую запись.
  var state = "idle"; // idle | asking | recording | transcribing
  // Ребёнок нажал «Разобрать», не остановив запись. Форму отправляем не
  // сейчас, а когда файл ляжет во вход: до события `stop` его нет вовсе, и
  // прежняя форма уезжала без голоса, ради которого её и заполняли.
  var sendWhenReady = false;
  var sendWith = null;

  // Формат выбирает браузер: Chrome и Firefox дают webm, Safari — mp4.
  // Расширение должно совпасть с тем, что принимает сервер.
  function extensionFor(type) {
    if (type.indexOf("mp4") >= 0) return ".mp4";
    if (type.indexOf("ogg") >= 0) return ".ogg";
    if (type.indexOf("aac") >= 0) return ".aac";
    if (type.indexOf("m4a") >= 0) return ".m4a";
    if (type.indexOf("wav") >= 0) return ".wav";
    if (type.indexOf("mpeg") >= 0) return ".mp3";
    return ".webm";
  }

  function seconds() {
    return Math.round((Date.now() - startedAt) / 1000);
  }

  function clock(total) {
    var minutes = Math.floor(total / 60);
    var rest = total % 60;
    return minutes + ":" + (rest < 10 ? "0" : "") + rest;
  }

  function dropPreview() {
    if (preview) {
      preview.querySelector("audio").pause();
      preview.remove();
      preview = null;
    }
    if (previewUrl) URL.revokeObjectURL(previewUrl);
    previewUrl = null;
  }

  // Прослушать записанное до отправки. Иначе о том, что микрофон не работал
  // или запись оборвалась, ребёнок узнавал только из ответа сервера.
  function showPreview(file) {
    dropPreview();
    preview = document.createElement("div");
    preview.className = "record-preview";

    previewUrl = URL.createObjectURL(file);
    var player = document.createElement("audio");
    player.controls = true;
    player.src = previewUrl;
    preview.appendChild(player);

    preview.appendChild(action("Перезаписать", function () {
      forgetRecording();
      startButton.click();
    }));
    preview.appendChild(action("Удалить запись", forgetRecording));

    if (status && status.parentNode) {
      status.parentNode.insertBefore(preview, status.nextSibling);
    } else {
      form.appendChild(preview);
    }
  }

  function action(label, run) {
    var button = document.createElement("button");
    button.type = "button";
    button.className = "button button-soft button-tiny";
    button.textContent = label;
    button.addEventListener("click", run);
    return button;
  }

  // Записанный файл узнаётся по себе, а не по префиксу имени: выбранный
  // ребёнком «zapis_uroka.mp3» снимался вместе с записью. Сравниваются имя,
  // размер и время создания — браузер не обещает, что `input.files` вернёт
  // тот же объект File, который в него положили.
  var recorded = null;

  function isRecorded(file) {
    return !!recorded && file.name === recorded.name &&
      file.size === recorded.size && file.lastModified === recorded.lastModified;
  }

  function withoutRecording() {
    var carrier = new DataTransfer();
    Array.prototype.forEach.call(voiceInput.files || [], function (kept) {
      if (!isRecorded(kept)) carrier.items.add(kept);
    });
    return carrier;
  }

  // Снять именно записанное, а не первый попавшийся файл: во вход голоса
  // ребёнок мог до этого выбрать файл сам.
  function forgetRecording() {
    voiceInput.files = withoutRecording().files;
    recorded = null;
    dropPreview();
    say("");
    refresh();
  }

  function finish() {
    if (ticker) {
      clearInterval(ticker);
      ticker = null;
    }
    state = "idle";
    startButton.hidden = false;
    stopButton.hidden = true;
    form.classList.remove("is-recording");
  }

  function releaseMicrophone() {
    if (microphone) microphone.getTracks().forEach(function (track) { track.stop(); });
    microphone = null;
  }

  function cancelRecording() {
    recordingId++;
    sendWhenReady = false;
    sendWith = null;
    releaseMicrophone();
    if (recorder && recorder.state === "recording") recorder.stop();
    recorder = null;
    if (dictationRequest) dictationRequest.abort();
    dictationRequest = null;
    finish();
  }

  window.addEventListener("pagehide", function () {
    if (state !== "idle") {
      cancelRecording();
      say("");
    }
  });

  function transcribeFile(file, id) {
    state = "transcribing";
    stopButton.hidden = true;
    say("Распознаю запись…");
    var body = new FormData();
    body.append("file", file);
    dictationRequest = new AbortController();
    fetch(dictation, { method: "POST", body: body, signal: dictationRequest.signal })
      .then(function (response) {
        if (!response.ok) throw new Error("dictation failed");
        return response.json();
      })
      .then(function (result) {
        if (id !== recordingId) return;
        var field = form.elements.note;
        var combined = field.value.trim() ? field.value.trimEnd() + "\n" + result.text : result.text;
        if (combined.length > field.maxLength) {
          say("Запись не помещается в поле. Сократи текст и запиши ещё раз.");
          return;
        }
        field.value = combined;
        field.dispatchEvent(new Event("input", { bubbles: true }));
        field.focus();
        say("Запись добавлена. Проверь текст.");
      })
      .catch(function () {
        if (id === recordingId) say("Не удалось распознать запись. Попробуй ещё раз.");
      })
      .finally(function () {
        if (id !== recordingId) return;
        dictationRequest = null;
        finish();
      });
  }

  startButton.addEventListener("click", function () {
    if (state !== "idle") return;
    // Кнопка прячется СРАЗУ, до ответа на запрос разрешения: иначе второе
    // нажатие успевало проскочить, пока браузер показывает диалог доступа.
    state = "asking";
    startButton.hidden = true;
    say("Спрашиваю разрешение на микрофон…");

    var id = ++recordingId;
    navigator.mediaDevices.getUserMedia({ audio: true }).then(function (stream) {
      if (id !== recordingId) {
        stream.getTracks().forEach(function (track) { track.stop(); });
        return;
      }
      microphone = stream;
      var chunks = [];
      recorder = new MediaRecorder(stream);
      var current = recorder;
      startedAt = Date.now();
      dropPreview();

      recorder.addEventListener("dataavailable", function (event) {
        if (event.data && event.data.size) chunks.push(event.data);
      });

      current.addEventListener("error", function () {
        if (id !== recordingId) return;
        cancelRecording();
        say("Запись прервалась. Попробуй ещё раз.");
      });

      current.addEventListener("stop", function () {
        if (id !== recordingId) return;
        // Микрофон отпускаем сразу: индикатор записи в браузере не должен
        // гореть после того, как ребёнок закончил говорить.
        releaseMicrophone();
        recorder = null;
        var type = current.mimeType || (chunks[0] && chunks[0].type) || "audio/webm";
        var blob = new Blob(chunks, { type: type });
        if (!blob.size || (dictation && maxBytes && blob.size > maxBytes)) {
          cancelRecording();
          say(blob.size ? "Запись слишком большая. Попробуй записать короче." :
            "Запись пустая. Проверь микрофон и попробуй ещё раз.");
          return;
        }
        var file = new File([blob], "zapis" + extensionFor(type), { type: type });
        if (dictation) {
          clearInterval(ticker);
          ticker = null;
          transcribeFile(file, id);
          return;
        }

        // Запись становится обычным вложением: форма уходит тем же POST, и
        // сервер не знает разницы между ней и выбранным файлом.
        try {
          var carrier = withoutRecording();
          carrier.items.add(file);
          voiceInput.files = carrier.files;
        } catch (_) {
          cancelRecording();
          fallback.hidden = false;
          startButton.hidden = true;
          say("Не удалось прикрепить запись. Можно выбрать файл записи.");
          return;
        }
        recorded = file;

        say("Записано " + clock(seconds()) + " — послушай, прежде чем отправлять");
        finish();
        showPreview(file);
        refresh();
        if (sendWhenReady) {
          sendWhenReady = false;
          // `requestSubmit`, а не `submit()`: тот не порождает события, и
          // «идёт работа» не появлялось — второе нажатие отправляло форму
          // снова. С нажатой кнопкой едут и её значение, и `formaction`.
          if (!form.requestSubmit) form.submit();
          else if (sendWith) form.requestSubmit(sendWith);
          else form.requestSubmit();
        }
      });

      recorder.start();
      state = "recording";
      say("Идёт запись 0:00");
      stopButton.hidden = false;
      form.classList.add("is-recording");
      ticker = setInterval(function () {
        var passed = seconds();
        if (passed >= maxSeconds) {
          say("Дольше " + clock(maxSeconds) + " записывать нельзя — останавливаю");
          if (recorder && recorder.state !== "inactive") recorder.stop();
          return;
        }
        say("Идёт запись " + clock(passed) + " из " + clock(maxSeconds));
      }, 1000);
    }).catch(function () {
      // Рекордер может не запуститься и после выдачи доступа к микрофону.
      if (id !== recordingId) return;
      cancelRecording();
      say(fallback ? "Микрофон недоступен — можно выбрать файл записи" : "Микрофон недоступен.");
      if (fallback) {
        fallback.hidden = false;
        startButton.hidden = true;
      }
    });
  });

  stopButton.addEventListener("click", function () {
    if (recorder && recorder.state !== "inactive") recorder.stop();
  });

  // Отправка во время записи: сначала дописываем файл, потом отправляем.
  // Прежде обработчика не было вовсе, и «Разобрать» уводило форму без голоса —
  // ребёнок получал разбор пустой задачи или отказ «расскажи задачу».
  form.addEventListener("submit", function (event) {
    if (dictation && state !== "idle") {
      event.preventDefault();
      if (state === "recording" && recorder && recorder.state !== "inactive") recorder.stop();
      return;
    }
    if (state === "recording") {
      event.preventDefault();
      sendWhenReady = true;
      sendWith = event.submitter || null;
      say("Дописываю запись и отправляю…");
      if (recorder && recorder.state !== "inactive") recorder.stop();
    } else if (state === "asking") {
      event.preventDefault();
      say("Подожди: жду разрешения на микрофон. Нажми «Разобрать» ещё раз.");
    }
  });
})();
