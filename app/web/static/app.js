// Единственный скрипт проекта. Нужен ровно для того, что разметкой не делается:
// записать голос микрофоном, показать список прикреплённого и дать снять
// лишнее. Всё остальное на страницах — обычные формы, и таким остаётся.
//
// Загружается отдельным файлом, а не inline: политика страниц
// `default-src 'self'` разрешает скрипт со своего адреса и запрещает
// встроенный — так внедрённый в разметку код остаётся неисполнимым.
//
// Прогрессивное улучшение: без скрипта форма работает как обычная —
// выбор файла, отправка, разбор.
(function () {
  "use strict";

  var form = document.querySelector("[data-recorder]");
  if (!form) return;

  var inputs = Array.prototype.slice.call(form.querySelectorAll("[data-files]"));
  var list = form.querySelector("[data-attachments]");
  var startButton = form.querySelector("[data-record-start]");
  var stopButton = form.querySelector("[data-record-stop]");
  var status = form.querySelector("[data-record-status]");
  var fallback = form.querySelector("[data-record-fallback]");

  function say(text) {
    if (status) status.textContent = text || "";
  }

  // --- список прикреплённого --------------------------------------------
  // Файлы лежат в нескольких input (скрепка, камера, микрофон), и каждый
  // хранит свой набор. Список собирается по всем — ребёнок должен видеть,
  // что именно уедет, одним перечнем.
  function refresh() {
    if (!list) return;
    list.textContent = "";
    var total = 0;

    inputs.forEach(function (input) {
      Array.prototype.forEach.call(input.files || [], function (file, index) {
        total += 1;
        var item = document.createElement("li");
        item.textContent = file.name;

        var drop = document.createElement("button");
        drop.type = "button";
        drop.className = "drop";
        drop.textContent = "×";
        drop.title = "Убрать " + file.name;
        drop.addEventListener("click", function () {
          remove(input, index);
        });

        item.appendChild(drop);
        list.appendChild(item);
      });
    });

    list.hidden = total === 0;
  }

  // Убрать один файл: FileList только для чтения, поэтому набор собирается
  // заново без ненужного.
  function remove(input, index) {
    var carrier = new DataTransfer();
    Array.prototype.forEach.call(input.files || [], function (file, position) {
      if (position !== index) carrier.items.add(file);
    });
    input.files = carrier.files;
    refresh();
    say("");
  }

  inputs.forEach(function (input) {
    input.addEventListener("change", refresh);
  });
  refresh();

  // --- запись голоса микрофоном -----------------------------------------
  var canRecord = window.MediaRecorder
    && navigator.mediaDevices
    && navigator.mediaDevices.getUserMedia
    && window.DataTransfer;

  if (!canRecord || !startButton) {
    // Старый браузер или незащищённое соединение: остаётся выбор файла.
    return;
  }

  var voiceInput = fallback ? fallback.querySelector("[data-files]") : null;
  if (!voiceInput) return;

  if (fallback) fallback.hidden = true;
  startButton.hidden = false;

  var recorder = null;
  var chunks = [];
  var startedAt = 0;

  // Формат выбирает браузер: Chrome и Firefox дают webm, Safari — mp4.
  // Расширение должно совпасть с тем, что принимает сервер.
  function extensionFor(type) {
    if (type.indexOf("mp4") >= 0) return ".mp4";
    if (type.indexOf("ogg") >= 0) return ".ogg";
    return ".webm";
  }

  startButton.addEventListener("click", function () {
    navigator.mediaDevices.getUserMedia({ audio: true }).then(function (stream) {
      chunks = [];
      recorder = new MediaRecorder(stream);
      startedAt = Date.now();

      recorder.addEventListener("dataavailable", function (event) {
        if (event.data && event.data.size) chunks.push(event.data);
      });

      recorder.addEventListener("stop", function () {
        // Микрофон отпускаем сразу: индикатор записи в браузере не должен
        // гореть после того, как ребёнок закончил говорить.
        stream.getTracks().forEach(function (track) { track.stop(); });

        var type = recorder.mimeType || "audio/webm";
        var file = new File(
          [new Blob(chunks, { type: type })],
          "zapis" + extensionFor(type),
          { type: type }
        );

        // Запись становится обычным вложением: форма уходит тем же POST, и
        // сервер не знает разницы между ней и выбранным файлом.
        var carrier = new DataTransfer();
        Array.prototype.forEach.call(voiceInput.files || [], function (kept) {
          carrier.items.add(kept);
        });
        carrier.items.add(file);
        voiceInput.files = carrier.files;

        say("Записано " + Math.round((Date.now() - startedAt) / 1000) + " с");
        startButton.hidden = false;
        stopButton.hidden = true;
        form.classList.remove("is-recording");
        refresh();
      });

      recorder.start();
      say("Идёт запись… говори задачу");
      startButton.hidden = true;
      stopButton.hidden = false;
      form.classList.add("is-recording");
    }).catch(function () {
      // Отказ в доступе к микрофону — не поломка: возвращаем выбор файла.
      say("Микрофон недоступен — можно выбрать файл записи");
      if (fallback) fallback.hidden = false;
      startButton.hidden = true;
    });
  });

  stopButton.addEventListener("click", function () {
    if (recorder && recorder.state !== "inactive") recorder.stop();
  });
})();
