// Первый и единственный скрипт проекта. Нужен ровно для двух вещей, которые
// разметкой не делаются: записать голос микрофоном и показать имя выбранного
// файла. Всё остальное на страницах — обычные формы, и таким остаётся.
//
// Загружается отдельным файлом, а не inline: политика страниц
// `default-src 'self'` разрешает скрипт со своего адреса и запрещает
// встроенный — так внедрённый в разметку код остаётся неисполнимым.
//
// Прогрессивное улучшение: без скрипта (и без разрешения на микрофон) формы
// работают как раньше — выбором файла.
(function () {
  "use strict";

  var recorderBox = document.querySelector("[data-recorder]");
  if (!recorderBox) return;

  var photoInput = recorderBox.querySelector("[data-file-photo]");
  var input = recorderBox.querySelector("[data-file-voice]");
  var startButton = recorderBox.querySelector("[data-record-start]");
  var stopButton = recorderBox.querySelector("[data-record-stop]");
  var status = recorderBox.querySelector("[data-record-status]");
  var fallback = recorderBox.querySelector("[data-record-fallback]");

  function say(text) {
    status.textContent = text;
  }

  // Способ один за раз: выбранное фото отменяет запись и наоборот. Иначе на
  // сервер уедут оба файла, и какой из них задача — непонятно.
  function forget(other) {
    if (other) other.value = "";
  }

  if (photoInput) {
    photoInput.addEventListener("change", function () {
      if (!photoInput.files || !photoInput.files.length) return;
      forget(input);
      say("Фото выбрано: " + photoInput.files[0].name);
    });
  }

  var canRecord = window.MediaRecorder
    && navigator.mediaDevices
    && navigator.mediaDevices.getUserMedia
    && window.DataTransfer;

  if (!canRecord) {
    // Старый браузер или незащищённое соединение: остаётся выбор файла.
    return;
  }

  fallback.hidden = true;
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
        var blob = new Blob(chunks, { type: type });
        var file = new File([blob], "zapis" + extensionFor(type), { type: type });

        // Файл кладётся в тот же input, что и при обычном выборе: форма
        // отправляется как была, обычным POST, и сервер не знает разницы.
        var carrier = new DataTransfer();
        carrier.items.add(file);
        input.files = carrier.files;
        forget(photoInput);

        var seconds = Math.round((Date.now() - startedAt) / 1000);
        say("Записано " + seconds + " с. Можно отправлять.");
        startButton.hidden = false;
        stopButton.hidden = true;
        recorderBox.classList.remove("is-recording");
      });

      recorder.start();
      say("Идёт запись… говори задачу.");
      forget(photoInput);
      startButton.hidden = true;
      stopButton.hidden = false;
      recorderBox.classList.add("is-recording");
    }).catch(function () {
      // Отказ в доступе к микрофону — не поломка: возвращаем выбор файла.
      say("Микрофон недоступен. Можно выбрать файл записи.");
      fallback.hidden = false;
      startButton.hidden = true;
    });
  });

  stopButton.addEventListener("click", function () {
    if (recorder && recorder.state !== "inactive") recorder.stop();
  });
})();
