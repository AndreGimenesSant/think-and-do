import QtQuick
import Quickshell
import Quickshell.Hyprland
import Quickshell.Io
import Quickshell.Wayland
import qs.Commons
import qs.Commons as Commons
import qs.Ui

BarWidget {
  id: root
  moduleName: "andregimenessant.think-and-do"
  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  property bool popupOpen: false
  property bool daemonRunning: false
  property string agentState: "offline"   // offline | idle | starting | listening | transcribing | thinking | acting | confirming | reconnecting
  property string agentMode: "drive"      // drive | guide | answer
  property bool recording: false
  property bool speaking: false
  property bool handsFree: false
  property string handsFreeStatus: "off"  // off | standby | followup | hearing | transcribing | active_bargein
  property int handsFreeFollowup: 0
  property string handsFreeNotice: ""
  property string wakeHint: "Hey Do"
  property int queueCount: 0
  property string queuePreview: ""
  property var queueItems: []
  property bool voiceAvailable: true
  property string uiLang: ((Quickshell.env("LC_ALL") || Quickshell.env("LANG") || "").toLowerCase().indexOf("pt") === 0) ? "pt" : "en"
  property string labelText: ""
  property string lastRequest: ""
  property string lastSay: ""
  property string doneSummary: ""
  property string answerCard: ""
  property string lastError: ""
  property string errorCode: ""
  property int stepsTotal: 0
  property var pendingApproval: null
  property var drawings: []
  property var activeCursor: null
  property string pendingTextCmd: ""
  property string drawingsKey: ""
  property int lastCursorSeq: -1

  // Transient inline notice banner shown beneath the companion pill.
  property string inlineNotice: ""
  property bool inlineNoticeVisible: false
  property string lastNoticeSeen: ""
  property bool expectsReply: false
  property string lastPhase: ""

  readonly property bool hasActionableErrorCode: errorCode === "provider_quota_exceeded" || errorCode === "provider_auth_failed" || errorCode === "provider_missing_key" || errorCode === "provider_unconfigured" || errorCode === "provider_model_not_found"
  readonly property bool isBusy: agentState === "starting" || agentState === "listening" || agentState === "transcribing" || agentState === "thinking" || agentState === "acting" || agentState === "confirming"
  readonly property bool hasOverlayItems: (drawings && drawings.length > 0) || activeCursor !== null
  readonly property bool handsFreeActiveCue: handsFree && (handsFreeStatus === "followup" || handsFreeStatus === "hearing" || handsFreeStatus === "transcribing" || handsFreeNotice !== "")
  readonly property bool showTopOrb: isBusy || expectsReply || inlineNoticeVisible || handsFree || queueCount > 0 || ((lastError !== "" || errorCode !== "") && daemonRunning)

  function tr(en, pt) {
    return root.uiLang === "pt" ? pt : en
  }

  function close() {
    popupOpen = false
  }

  function homeBin(name) {
    var home = Quickshell.env("HOME") || ""
    return home !== "" ? (home + "/.local/bin/" + name) : name
  }

  function pollNow() {
    if (!stateProc.running) {
      stateProc.running = true
    }
  }

  function toggleDaemon() {
    Quickshell.execDetached([homeBin("think-and-do-voice"), "daemon-toggle"])
    quickPoll.restart()
  }

  function toggleVoice() {
    Quickshell.execDetached([homeBin("think-and-do-voice"), "toggle"])
    quickPoll.restart()
  }

  function toggleHandsFree() {
    Quickshell.execDetached([homeBin("think-and-do-voice"), "handsfree-toggle"])
    quickPoll.restart()
  }

  function cancelVoice() {
    Quickshell.execDetached([homeBin("think-and-do-voice"), "cancel"])
    quickPoll.restart()
  }

  function stopAgent() {
    if (root.recording) {
      cancelVoice()
    }
    if (root.agentState === "starting") {
      Quickshell.execDetached([homeBin("think-and-do-voice"), "daemon-stop"])
    } else {
      Quickshell.execDetached([homeBin("think-and-do-linux"), "--stop"])
    }
    quickPoll.restart()
  }

  function setAgentMode(mode) {
    root.agentMode = mode
    if (root.daemonRunning) {
      Quickshell.execDetached([homeBin("think-and-do-linux"), "--set-mode", mode])
      quickPoll.restart()
    }
  }

  function clearOverlay() {
    root.inlineNoticeVisible = false
    root.inlineNotice = ""
    Quickshell.execDetached([homeBin("think-and-do-linux"), "--clear-overlay"])
    quickPoll.restart()
  }

  function clearQueue() {
    Quickshell.execDetached([homeBin("think-and-do-voice"), "queue-clear"])
    quickPoll.restart()
  }

  function sendTextCommand() {
    var txt = cmdField.text.trim()
    if (txt === "") return
    cmdField.text = ""
    root.pendingTextCmd = txt
    root.popupOpen = false
    sendDelayTimer.restart()
  }

  function replyApproval(approved) {
    if (!root.pendingApproval || !root.pendingApproval.approval_id) return
    Quickshell.execDetached([
      homeBin("think-and-do-linux"),
      "--approve",
      String(root.pendingApproval.approval_id),
      approved ? "yes" : "no"
    ])
    quickPoll.restart()
  }

  function errorBannerText() {
    switch (root.errorCode) {
      case "provider_quota_exceeded":
        return tr(
          "Model quota reached — wait for reset or run `think-and-do setup` to switch provider.",
          "Cota do modelo esgotada — aguarde o reset ou rode `think-and-do setup` para trocar."
        )
      case "provider_rate_limited":
        return tr(
          "Provider rate limited — try again shortly.",
          "Limite de taxa atingido — tente novamente em instantes."
        )
      case "provider_auth_failed":
        return tr(
          "Provider sign-in expired — re-authenticate or run `think-and-do setup`.",
          "Login do provedor expirado — autentique novamente ou rode `think-and-do setup`."
        )
      case "provider_missing_key":
        return tr(
          "Missing API key — add it to ~/.config/think-and-do/env or run `think-and-do setup`.",
          "Chave de API ausente — configure ~/.config/think-and-do/env ou rode `think-and-do setup`."
        )
      case "provider_unconfigured":
        return tr(
          "No model configured — run `think-and-do setup` to choose a provider.",
          "Nenhum modelo configurado — rode `think-and-do setup` para escolher um provedor."
        )
      case "provider_model_not_found":
        return tr(
          "Model not found — run `think-and-do setup` to pick an available model.",
          "Modelo não encontrado — rode `think-and-do setup` para escolher um modelo disponível."
        )
      default:
        return root.lastError
    }
  }

  function handsFreeSubtitle() {
    if (!root.voiceAvailable && !root.handsFree) {
      return tr("Requires Superwhisper + pw-record", "Requer Superwhisper + pw-record")
    }
    if (!root.handsFree) {
      return tr("Say \"" + root.wakeHint + "\" or steer mid-action", "Diga \"" + root.wakeHint + "\" ou corrija em tempo real")
    }
    if (root.handsFreeNotice !== "") {
      return root.handsFreeNotice
    }
    switch (root.handsFreeStatus) {
      case "hearing":
      case "transcribing":
        return tr("Hearing your voice...", "Ouvindo sua voz...")
      case "active_bargein":
        return tr("Live — say \"stop\" or correct mid-action", "Ao vivo — diga \"para\" ou ajuste em tempo real")
      case "followup":
        return tr("Conversation active — speak freely (" + root.handsFreeFollowup + "s)", "Conversa ativa — pode falar direto (" + root.handsFreeFollowup + "s)")
      default:
        return root.wakeHint !== ""
          ? tr("Waiting for \"" + root.wakeHint + "\" (0 tokens idle)", "Aguardando \"" + root.wakeHint + "\" (0 tokens em silêncio)")
          : tr("Always listening (0 tokens in silence)", "Escuta direta ativa (0 tokens em silêncio)")
    }
  }

  function handsFreeBadgeColor() {
    if (root.handsFreeStatus === "hearing") return "#f38ba8"
    if (root.handsFreeStatus === "transcribing") return "#fab387"
    return "#34d399"
  }

  function handsFreeBadgeText() {
    if (root.handsFreeStatus === "hearing") {
      return tr("Hearing you...", "Ouvindo você...")
    }
    if (root.handsFreeStatus === "transcribing") {
      return tr("Transcribing...", "Transcrevendo...")
    }
    return tr("Listening", "Ouvindo")
  }

  function stateLabel() {
    switch (root.agentState) {
      case "starting": return root.labelText !== "" ? root.labelText : tr("Starting...", "Iniciando...")
      case "listening":
        if (root.recording) {
          return root.speaking
            ? tr("Hearing you... (runs when you pause)", "Ouvindo você... (executa ao pausar)")
            : tr("Listening... go ahead", "Ouvindo... pode falar")
        }
        return tr("Speak your command...", "Fale seu comando...")
      case "transcribing": return tr("Transcribing voice...", "Transcrevendo voz...")
      case "thinking": return tr("Thinking...", "Pensando...")
      case "acting":
        return root.labelText !== "" && root.labelText !== "Working" ? (tr("Acting · ", "Agindo · ") + root.labelText) : tr("Acting on screen...", "Agindo na tela...")
      case "confirming": return root.handsFree
        ? tr("Confirm (say \"allow\" or \"deny\")", "Confirmar (diga \"permitir\" ou \"negar\")")
        : tr("Confirm action", "Confirmar ação")
      case "reconnecting": return tr("Reconnecting to brain...", "Reconectando ao cérebro...")
      case "idle":
        if (root.handsFree && root.handsFreeNotice !== "") {
          return root.handsFreeNotice
        }
        if (root.handsFree && root.handsFreeStatus === "followup") {
          return tr("Speak freely (" + root.handsFreeFollowup + "s)", "Pode falar direto (" + root.handsFreeFollowup + "s)")
        }
        if (root.inlineNoticeVisible) {
          return tr("Done", "Concluído")
        }
        if (root.handsFree) {
          return root.wakeHint !== ""
            ? tr("Say \"" + root.wakeHint + "\"", "Diga \"" + root.wakeHint + "\"")
            : tr("Ready for voice", "Pronto para voz")
        }
        if (root.agentMode === "guide") return tr("Ready · Guide Mode (Teach)", "Pronto · Modo Guia (Instrutor)")
        if (root.agentMode === "answer") return tr("Ready · Answer Mode", "Pronto · Modo Resposta")
        return tr("Ready · Drive Mode", "Pronto · Modo Drive")
      default: return tr("Offline", "Desligado")
    }
  }

  function barGlyph() {
    switch (root.agentState) {
      case "listening": return "\u{F036C}"      // microphone
      case "transcribing":
      case "thinking": return "\u{F1336}"       // sparkle/brain
      case "acting": return root.agentMode === "guide" ? "\u{F03EB}" : (root.agentMode === "answer" ? "\u{F02FC}" : "\u{F01C0}")
      case "confirming": return "\u{F0028}"     // alert/shield
      case "idle": return root.agentMode === "guide" ? "\u{F03EB}" : (root.agentMode === "answer" ? "\u{F02FC}" : "\u{F01C0}")
      default: return "\u{F01C0}"               // pointer arrow glyph
    }
  }

  function modeAccent() {
    if (root.agentMode === "guide") return "#c084fc"
    if (root.agentMode === "answer") return "#60a5fa"
    return "#38bdf8"
  }

  function orbTopColor() {
    if (!root.daemonRunning && !root.isBusy) return "#94a3b8"
    if (root.agentMode === "guide") return "#e9d5ff"
    if (root.agentMode === "answer") return "#bfdbfe"
    return "#7dd3fc"
  }

  function orbBottomColor() {
    if (!root.daemonRunning && !root.isBusy) return "#475569"
    if (root.agentMode === "guide") return "#7e22ce"
    if (root.agentMode === "answer") return "#2563eb"
    return "#0284c7"
  }

  function dotColor() {
    switch (root.agentState) {
      case "listening": return "#f38ba8"
      case "transcribing": return "#fab387"
      case "thinking": return root.modeAccent()
      case "acting": return root.agentMode === "guide" ? "#c084fc" : (root.agentMode === "answer" ? "#60a5fa" : "#34d399")
      case "confirming": return "#f9e2af"
      case "starting": return "#94e2d5"
      case "reconnecting": return "#fab387"
      default: return root.daemonRunning ? root.modeAccent() : "#6c7086"
    }
  }

  Timer {
    id: pollTimer
    interval: root.isBusy || root.popupOpen || root.hasOverlayItems || root.handsFreeActiveCue ? 220 : (root.handsFree ? 750 : 1000)
    running: true
    repeat: true
    triggeredOnStart: true
    onTriggered: root.pollNow()
  }

  Timer {
    id: quickPoll
    interval: 140
    repeat: false
    onTriggered: root.pollNow()
  }

  Timer {
    id: noticeFadeTimer
    interval: 9000
    repeat: false
    onTriggered: {
      if (!root.isBusy && !root.expectsReply) {
        root.inlineNoticeVisible = false
      }
    }
  }

  Timer {
    id: sendDelayTimer
    interval: 180
    repeat: false
    onTriggered: {
      var txt = root.pendingTextCmd
      root.pendingTextCmd = ""
      if (txt === "") return
      // Route through think-and-do-voice send so typing also supports instant
      // daemon auto-start, zero-token stop words, steering, and queue chaining.
      Quickshell.execDetached([root.homeBin("think-and-do-voice"), "send", txt])
      quickPoll.restart()
    }
  }

  Process {
    id: stateProc
    command: [root.homeBin("think-and-do-voice"), "state"]
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        var raw = text.trim()
        if (raw === "") return
        try {
          var s = JSON.parse(raw)
          root.daemonRunning = !!s.running
          root.agentState = s.state || "offline"
          if (s.mode === "guide" || s.mode === "drive" || s.mode === "answer") {
            root.agentMode = s.mode
          }
          root.recording = !!s.recording
          root.speaking = !!s.speaking
          root.handsFree = !!s.handsfree
          root.handsFreeStatus = s.handsfree_status || "off"
          root.handsFreeFollowup = Number(s.handsfree_followup || 0)
          root.handsFreeNotice = s.handsfree_notice || ""
          if (s.wake_hint !== undefined) {
            root.wakeHint = String(s.wake_hint || "")
          }
          root.queueCount = Number(s.queue_count || 0)
          root.queuePreview = String(s.queue_preview || "")
          root.queueItems = Array.isArray(s.queue_items) ? s.queue_items : []
          if (s.voice_available !== undefined) {
            root.voiceAvailable = !!s.voice_available
          }
          if (s.lang === "pt" || s.lang === "en") {
            root.uiLang = s.lang
          }
          root.labelText = s.label || ""
          root.lastRequest = s.last_request || ""
          root.lastSay = s.last_say || ""
          root.expectsReply = !!s.expects_reply
          root.lastPhase = String(s.last_phase || "")
          root.doneSummary = s.done_summary || ""
          root.answerCard = s.answer_card || ""
          root.lastError = s.last_error || ""
          root.errorCode = s.error_code || ""
          root.stepsTotal = Number(s.steps_total || 0)
          root.pendingApproval = s.pending_approval || null

          var nextDrawings = Array.isArray(s.drawings) ? s.drawings : []
          var nextCursor = s.active_cursor || null
          var nextKey = JSON.stringify(nextDrawings) + "|" + JSON.stringify(nextCursor)
          if (nextKey !== root.drawingsKey) {
            root.drawings = nextDrawings
            root.activeCursor = nextCursor
            root.drawingsKey = nextKey
            if (nextCursor && Number(nextCursor.seq || 0) !== root.lastCursorSeq) {
              root.lastCursorSeq = Number(nextCursor.seq || 0)
              rippleAnim.restart()
            }
            overlayCanvas.requestPaint()
          }

          var candidateNotice = root.lastSay !== "" ? root.lastSay : root.doneSummary
          if (root.expectsReply && candidateNotice !== "") {
            root.lastNoticeSeen = candidateNotice
            root.inlineNotice = candidateNotice
            root.inlineNoticeVisible = true
            noticeFadeTimer.stop()
          } else if (candidateNotice !== "" && candidateNotice !== root.lastNoticeSeen) {
            root.lastNoticeSeen = candidateNotice
            root.inlineNotice = candidateNotice
            root.inlineNoticeVisible = true
            // Keep questions visible longer; auto-hide normal completion notices.
            noticeFadeTimer.interval = candidateNotice.indexOf("?") >= 0 ? 20000 : 8500
            noticeFadeTimer.restart()
          } else if (candidateNotice === "" && !root.isBusy) {
            root.lastNoticeSeen = ""
          }
        } catch (e) {
          // Ignore partial read
        }
      }
    }
  }

  WidgetButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: "  "
    fontFamily: "JetBrainsMono Nerd Font"
    active: root.isBusy || root.popupOpen
    tooltipText: "Think and Do: " + root.stateLabel() + tr("\nLeft-click: open · Right-click: talk · Middle: stop", "\nClique esquerdo: abrir · Clique direito: falar · Meio: parar")
    onPressed: function(mouseButton) {
      if (mouseButton === Qt.LeftButton) {
        root.popupOpen = !root.popupOpen
        root.pollNow()
      } else if (mouseButton === Qt.RightButton) {
        root.toggleVoice()
      } else if (mouseButton === Qt.MiddleButton) {
        root.stopAgent()
      }
    }

    // Mini status orb in the Omarchy bar matching the floating companion orb.
    Item {
      anchors.centerIn: parent
      width: Style.space(20)
      height: Style.space(20)

      Rectangle {
        anchors.centerIn: parent
        width: Style.space(20)
        height: Style.space(20)
        radius: width / 2
        color: root.dotColor()
        opacity: root.isBusy ? 0.34 : (root.daemonRunning ? 0.18 : 0.08)

        SequentialAnimation on scale {
          running: root.isBusy
          loops: Animation.Infinite
          NumberAnimation { from: 0.90; to: 1.15; duration: 700; easing.type: Easing.InOutSine }
          NumberAnimation { from: 1.15; to: 0.90; duration: 700; easing.type: Easing.InOutSine }
        }
      }

      Rectangle {
        anchors.centerIn: parent
        width: Style.space(15)
        height: Style.space(15)
        radius: width / 2
        gradient: Gradient {
          GradientStop { position: 0.0; color: root.orbTopColor() }
          GradientStop { position: 0.55; color: root.dotColor() }
          GradientStop { position: 1.0; color: root.orbBottomColor() }
        }
        border.width: 1
        border.color: root.daemonRunning || root.isBusy ? "#e0f2fe" : "#94a3b8"

        Text {
          anchors.centerIn: parent
          textFormat: Text.PlainText
          text: root.barGlyph()
          font.family: "JetBrainsMono Nerd Font"
          font.pixelSize: Style.space(9)
          color: "#0b1120"
        }
      }

      // Live microphone indicator dot when Hands-Free continuous listening is active.
      Rectangle {
        visible: root.handsFree
        width: Style.space(6)
        height: Style.space(6)
        radius: width / 2
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        color: (root.handsFreeStatus === "hearing" || root.handsFreeStatus === "transcribing") ? "#f38ba8" : "#34d399"
        border.width: 1
        border.color: "#0b1120"

        SequentialAnimation on opacity {
          running: root.handsFree
          loops: Animation.Infinite
          NumberAnimation { to: 0.35; duration: 850; easing.type: Easing.InOutSine }
          NumberAnimation { to: 1.0; duration: 850; easing.type: Easing.InOutSine }
        }
      }
    }
  }

  // Bar Control Popup (keyboard-focusable for silent text commands)
  PanelWindow {
    id: popup
    visible: root.popupOpen
    WlrLayershell.layer: WlrLayer.Overlay
    WlrLayershell.namespace: "omarchy-think-and-do-popup"
    WlrLayershell.keyboardFocus: WlrKeyboardFocus.OnDemand
    exclusionMode: ExclusionMode.Ignore
    color: "transparent"

    anchors {
      top: true
      right: true
    }
    margins {
      top: Style.space(8)
      right: Style.space(14)
    }

    implicitWidth: Style.space(376)
    implicitHeight: column.implicitHeight + Style.space(28)

    onVisibleChanged: {
      if (visible) {
        focusTimer.restart()
      }
    }

    Timer {
      id: focusTimer
      interval: 50
      repeat: false
      onTriggered: cmdField.forceActiveFocus()
    }

    HyprlandFocusGrab {
      active: root.popupOpen
      windows: [popup]
      onCleared: root.popupOpen = false
    }

    Rectangle {
      anchors.fill: parent
      radius: Style.space(14)
      color: Commons.Color.popups.background
      border.width: Math.max(1, Style.space(1))
      border.color: Commons.Color.popups.border

      Keys.onEscapePressed: root.popupOpen = false

      Column {
        id: column
        anchors.fill: parent
        anchors.margins: Style.space(14)
        spacing: Style.space(10)

        Row {
          width: parent.width
          spacing: Style.space(8)

          Rectangle {
            width: Style.space(10)
            height: Style.space(10)
            radius: width / 2
            color: root.dotColor()
            anchors.verticalCenter: parent.verticalCenter
          }

          Column {
            width: parent.width - Style.space(18) - daemonSwitch.width - Style.space(8)
            spacing: Style.space(1)
            anchors.verticalCenter: parent.verticalCenter

            Text {
              width: parent.width
              textFormat: Text.PlainText
              text: "Think and Do · Omarchy"
              color: Commons.Color.popups.text
              font.family: Style.font.family
              font.pixelSize: Style.font.subtitle
              font.bold: true
            }

            Text {
              width: parent.width
              textFormat: Text.PlainText
              text: root.stateLabel()
              color: Commons.Color.popups.text
              opacity: 0.78
              font.family: Style.font.family
              font.pixelSize: Style.font.caption
              elide: Text.ElideRight
            }
          }

          ToggleSwitch {
            id: daemonSwitch
            checked: root.daemonRunning
            anchors.verticalCenter: parent.verticalCenter
            onToggled: root.toggleDaemon()
          }
        }

        PanelSeparator {
          width: parent.width
        }

        // 3-Mode Selector: Drive (Act), Guide (Teach), Answer
        Row {
          width: parent.width
          spacing: Style.space(8)

          Button {
            width: (parent.width - Style.space(16)) / 3
            bordered: true
            selected: root.agentMode === "drive"
            text: root.tr("Drive (Act)", "Drive (Agir)")
            onClicked: root.setAgentMode("drive")
          }

          Button {
            width: (parent.width - Style.space(16)) / 3
            bordered: true
            selected: root.agentMode === "guide"
            text: root.tr("Guide (Teach)", "Guia (Instrutor)")
            onClicked: root.setAgentMode("guide")
          }

          Button {
            width: (parent.width - Style.space(16)) / 3
            bordered: true
            selected: root.agentMode === "answer"
            text: root.tr("Answer", "Resposta")
            onClicked: root.setAgentMode("answer")
          }
        }

        Row {
          width: parent.width
          spacing: Style.space(8)

          Button {
            width: root.recording ? parent.width - cancelBtn.width - Style.space(8) : parent.width
            bordered: true
            selected: root.recording
            enabled: root.voiceAvailable || root.recording
            opacity: enabled ? 1.0 : 0.55
            text: root.recording
              ? (root.speaking
                ? root.tr("Hearing you... (auto-runs on pause)", "Ouvindo você... (envia ao pausar)")
                : root.tr("Listening... speak now", "Ouvindo... pode falar"))
              : (root.voiceAvailable
                ? root.tr("Talk  (Super+Shift+V · auto-runs)", "Falar  (Super+Shift+V · automático)")
                : root.tr("Voice needs Superwhisper (text ready)", "Voz requer Superwhisper (texto pronto)"))
            onClicked: root.toggleVoice()
          }

          Button {
            id: cancelBtn
            visible: root.recording
            bordered: true
            text: root.tr("Cancel", "Cancelar")
            onClicked: root.cancelVoice()
          }
        }

        // Continuous Hands-Free Mode (Local VAD + Wake Word + Real-Time Barge-In)
        Row {
          width: parent.width
          spacing: Style.space(8)
          opacity: (root.voiceAvailable || root.handsFree) ? 1.0 : 0.55

          Column {
            width: parent.width - handsFreeSwitch.width - Style.space(8)
            spacing: Style.space(1)
            anchors.verticalCenter: parent.verticalCenter

            Text {
              width: parent.width
              textFormat: Text.PlainText
              text: root.tr("Hands-Free (Always Listening)", "Mãos-Livres (Escuta Contínua)")
              color: Commons.Color.popups.text
              font.family: Style.font.family
              font.pixelSize: Style.font.caption
              font.bold: true
              elide: Text.ElideRight
            }

            Text {
              width: parent.width
              textFormat: Text.PlainText
              text: root.handsFreeSubtitle()
              color: root.handsFree ? "#34d399" : Commons.Color.popups.text
              opacity: root.handsFree ? 0.95 : 0.7
              font.family: Style.font.family
              font.pixelSize: Style.font.caption
              elide: Text.ElideRight
            }
          }

          ToggleSwitch {
            id: handsFreeSwitch
            checked: root.handsFree
            enabled: root.voiceAvailable || root.handsFree
            anchors.verticalCenter: parent.verticalCenter
            onToggled: root.toggleHandsFree()
          }
        }

        Row {
          width: parent.width
          spacing: Style.space(6)

          TextField {
            id: cmdField
            width: parent.width - sendBtn.width - Style.space(6)
            placeholderText: root.tr("Or type what you want to do...", "Ou digite o que deseja fazer...")
            onAccepted: root.sendTextCommand()
          }

          Button {
            id: sendBtn
            bordered: true
            text: root.tr("Go", "Ir")
            onClicked: root.sendTextCommand()
          }
        }

        // Approval Banner (visible only when pending_approval is set)
        Column {
          visible: root.pendingApproval !== null
          width: parent.width
          spacing: Style.space(6)

          PanelSeparator {
            width: parent.width
          }

          Text {
            width: parent.width
            textFormat: Text.PlainText
            text: root.tr("Allow action? ", "Permitir ação? ") + (root.pendingApproval ? (root.pendingApproval.step_summary || "") : "")
            color: Commons.Color.popups.text
            font.family: Style.font.family
            font.pixelSize: Style.font.caption
            font.bold: true
            wrapMode: Text.WordWrap
          }

          Text {
            visible: root.pendingApproval !== null && String(root.pendingApproval.risk_category || "") !== ""
            width: parent.width
            textFormat: Text.PlainText
            text: root.tr("Risk: ", "Risco: ") + (root.pendingApproval ? String(root.pendingApproval.risk_category || "") : "")
            color: "#f9e2af"
            font.family: Style.font.family
            font.pixelSize: Style.font.caption
            elide: Text.ElideRight
          }

          Row {
            width: parent.width
            spacing: Style.space(8)

            Button {
              width: (parent.width - Style.space(8)) / 2
              bordered: true
              selected: true
              text: root.tr("Allow", "Permitir")
              onClicked: root.replyApproval(true)
            }

            Button {
              width: (parent.width - Style.space(8)) / 2
              bordered: true
              text: root.tr("Deny", "Negar")
              onClicked: root.replyApproval(false)
            }
          }
        }

        // Actionable quota / auth / unconfigured banner when error_code is set
        Rectangle {
          visible: root.hasActionableErrorCode
          width: parent.width
          height: errorBannerTextItem.implicitHeight + Style.space(12)
          radius: Style.space(8)
          color: Commons.Color.popups.background
          border.width: 1
          border.color: "#f38ba8"

          Text {
            id: errorBannerTextItem
            anchors.fill: parent
            anchors.margins: Style.space(6)
            textFormat: Text.PlainText
            text: root.errorBannerText()
            color: "#f38ba8"
            font.family: Style.font.family
            font.pixelSize: Style.font.caption
            wrapMode: Text.WordWrap
          }
        }

        Column {
          visible: root.lastRequest !== "" || root.lastSay !== "" || root.doneSummary !== "" || root.lastError !== "" || root.stepsTotal > 0
          width: parent.width
          spacing: Style.space(4)

          PanelSeparator {
            width: parent.width
          }

          Text {
            visible: root.lastRequest !== ""
            width: parent.width
            textFormat: Text.PlainText
            text: root.tr("Request: ", "Pedido: ") + root.lastRequest
            color: Commons.Color.popups.text
            opacity: 0.85
            font.family: Style.font.family
            font.pixelSize: Style.font.caption
            wrapMode: Text.WordWrap
            maximumLineCount: 2
            elide: Text.ElideRight
          }

          Text {
            visible: root.lastSay !== "" || root.doneSummary !== ""
            width: parent.width
            textFormat: Text.PlainText
            text: (root.lastSay !== "" ? root.tr("Reply: ", "Resposta: ") + root.lastSay : root.tr("Done: ", "Concluído: ") + root.doneSummary)
            color: root.modeAccent()
            font.family: Style.font.family
            font.pixelSize: Style.font.caption
            wrapMode: Text.WordWrap
            maximumLineCount: 3
            elide: Text.ElideRight
          }

          Text {
            visible: root.lastError !== "" && !root.hasActionableErrorCode
            width: parent.width
            textFormat: Text.PlainText
            text: root.tr("Notice: ", "Aviso: ") + root.lastError
            color: "#f38ba8"
            font.family: Style.font.family
            font.pixelSize: Style.font.caption
            wrapMode: Text.WordWrap
            maximumLineCount: 2
            elide: Text.ElideRight
          }
        }

        Column {
          visible: root.queueCount > 0
          width: parent.width
          spacing: Style.space(4)

          PanelSeparator {
            width: parent.width
          }

          Row {
            width: parent.width
            spacing: Style.space(8)

            Text {
              width: parent.width - clearQueueBtn.width - Style.space(8)
              anchors.verticalCenter: parent.verticalCenter
              textFormat: Text.PlainText
              text: root.tr("Up next (" + root.queueCount + ")", "Na fila (" + root.queueCount + ")")
              color: "#34d399"
              font.family: Style.font.family
              font.pixelSize: Style.font.caption
              font.bold: true
            }

            Button {
              id: clearQueueBtn
              bordered: true
              text: root.tr("Clear queue", "Limpar fila")
              onClicked: root.clearQueue()
            }
          }

          Text {
            width: parent.width
            textFormat: Text.PlainText
            text: root.queueItems.map(function(it, i) { return (i + 1) + ". " + it }).join("\n")
            color: Commons.Color.popups.text
            opacity: 0.85
            font.family: Style.font.family
            font.pixelSize: Style.font.caption
            wrapMode: Text.WordWrap
            maximumLineCount: 4
            elide: Text.ElideRight
          }
        }

        Row {
          visible: root.isBusy || root.hasOverlayItems || root.answerCard !== ""
          width: parent.width
          spacing: Style.space(8)

          Button {
            visible: root.isBusy
            width: (root.hasOverlayItems || root.answerCard !== "") ? (parent.width - Style.space(8)) / 2 : parent.width
            bordered: true
            text: root.tr("Stop (Super+Shift+Esc)", "Parar (Super+Shift+Esc)")
            onClicked: root.stopAgent()
          }

          Button {
            visible: root.hasOverlayItems || root.answerCard !== ""
            width: root.isBusy ? (parent.width - Style.space(8)) / 2 : parent.width
            bordered: true
            text: root.tr("Clear overlay", "Limpar tela")
            onClicked: root.clearOverlay()
          }
        }
      }
    }
  }

  // 1. Floating Companion Orb + Status Pill + Inline Notice Bubble
  // Full-screen transparent overlay masked strictly to `orbColumn` (100% click-through
  // elsewhere) so the orb glides smoothly in 2D to the opposite quadrant of active actions
  // or annotations, then returns to notch-safe top-center when idle.
  PanelWindow {
    id: companionPill
    visible: root.showTopOrb
    WlrLayershell.layer: WlrLayer.Overlay
    WlrLayershell.namespace: "omarchy-think-and-do-pill"
    WlrLayershell.keyboardFocus: WlrKeyboardFocus.None
    exclusionMode: ExclusionMode.Ignore
    color: "transparent"
    mask: Region { item: orbColumn }

    anchors {
      top: true
      bottom: true
      left: true
      right: true
    }

    property bool hasDodgeTarget: false
    property bool dodgeRight: false
    property bool dodgeBottom: false
    property bool posInitialized: false

    function finiteCoord(v) {
      if (v === undefined || v === null || v === "" || typeof v === "boolean") return NaN
      var n = Number(v)
      return isFinite(n) ? n : NaN
    }

    function clampUnit(n) {
      return Math.max(0, Math.min(1, n))
    }

    function extractFocusPoint() {
      if (root.activeCursor) {
        var cx = finiteCoord(root.activeCursor.x)
        var cy = finiteCoord(root.activeCursor.y)
        if (isFinite(cx) && isFinite(cy)) {
          return { x: clampUnit(cx), y: clampUnit(cy) }
        }
      }
      if (root.drawings && root.drawings.length > 0) {
        var d = root.drawings[root.drawings.length - 1]
        if (d) {
          var kind = String(d.kind || "")
          var dx = finiteCoord(d.x)
          var dy = finiteCoord(d.y)
          if (kind === "box" || kind === "highlight" || kind === "ellipse") {
            var dw = finiteCoord(d.w)
            var dh = finiteCoord(d.h)
            if (isFinite(dx) && isFinite(dy)) {
              return {
                x: clampUnit(dx + (isFinite(dw) ? dw / 2 : 0)),
                y: clampUnit(dy + (isFinite(dh) ? dh / 2 : 0))
              }
            }
          } else if (kind === "arrow" || kind === "line") {
            var x2 = finiteCoord(d.x2)
            var y2 = finiteCoord(d.y2)
            if (isFinite(x2) && isFinite(y2)) {
              return { x: clampUnit(x2), y: clampUnit(y2) }
            }
            if (isFinite(dx) && isFinite(dy)) {
              return { x: clampUnit(dx), y: clampUnit(dy) }
            }
          } else if (isFinite(dx) && isFinite(dy)) {
            return { x: clampUnit(dx), y: clampUnit(dy) }
          }
        }
      }
      return null
    }

    function updateDodgeState() {
      var pt = extractFocusPoint()
      if (pt !== null) {
        var wasDodging = companionPill.hasDodgeTarget
        companionPill.hasDodgeTarget = true

        if (root.answerCard !== "") {
          companionPill.dodgeRight = false
        } else if (pt.x < 0.45) {
          companionPill.dodgeRight = true
        } else if (pt.x > 0.55) {
          companionPill.dodgeRight = false
        } else if (!wasDodging) {
          companionPill.dodgeRight = (pt.x < 0.5)
        }

        if (pt.y < 0.45) {
          companionPill.dodgeBottom = true
        } else if (pt.y > 0.55) {
          companionPill.dodgeBottom = false
        } else if (!wasDodging) {
          companionPill.dodgeBottom = (pt.y < 0.5)
        }
      } else if (!root.isBusy && !root.hasOverlayItems) {
        companionPill.hasDodgeTarget = false
      } else if (root.answerCard !== "") {
        companionPill.dodgeRight = false
      }
    }

    function schedulePosInit() {
      if (visible && !posInitialized && width > 0 && height > 0) {
        Qt.callLater(function() {
          if (companionPill.visible && companionPill.width > 0 && companionPill.height > 0) {
            companionPill.posInitialized = true
          }
        })
      }
    }

    Component.onCompleted: {
      updateDodgeState()
      schedulePosInit()
    }
    onVisibleChanged: {
      if (!visible) {
        posInitialized = false
      } else {
        updateDodgeState()
        schedulePosInit()
      }
    }
    onWidthChanged: schedulePosInit()
    onHeightChanged: schedulePosInit()

    Connections {
      target: root
      function onActiveCursorChanged() { companionPill.updateDodgeState() }
      function onDrawingsChanged() { companionPill.updateDodgeState() }
      function onIsBusyChanged() { companionPill.updateDodgeState() }
      function onHasOverlayItemsChanged() { companionPill.updateDodgeState() }
      function onAnswerCardChanged() { companionPill.updateDodgeState() }
    }

    readonly property real targetOrbX: {
      var orbW = Math.max(orbColumn.implicitWidth, orbColumn.width, Style.space(220))
      var sideSafe = Style.space(24)
      var centerX = Math.max(sideSafe, (companionPill.width - orbW) / 2)
      var maxX = Math.max(sideSafe, companionPill.width - orbW - sideSafe)
      if (!companionPill.hasDodgeTarget) {
        if (root.answerCard !== "") {
          var cardW = Math.max(answerPanel.width, answerPanel.implicitWidth)
          return Math.max(sideSafe, Math.min(centerX, companionPill.width - cardW - orbW - Style.space(36)))
        }
        return centerX
      }
      return (companionPill.dodgeRight && root.answerCard === "") ? maxX : sideSafe
    }

    readonly property real targetOrbY: {
      var orbH = Math.max(orbColumn.implicitHeight, orbColumn.height, Style.space(80))
      var topSafe = Style.space(44)
      var bottomSafe = Style.space(24)
      var maxY = Math.max(topSafe, companionPill.height - orbH - bottomSafe)
      return (companionPill.hasDodgeTarget && companionPill.dodgeBottom) ? maxY : topSafe
    }

    Column {
      id: orbColumn
      x: companionPill.targetOrbX
      y: companionPill.targetOrbY
      spacing: Style.space(6)

      Behavior on x {
        enabled: companionPill.posInitialized
        NumberAnimation {
          duration: Style.duration(320)
          easing.type: Easing.OutCubic
        }
      }

      Behavior on y {
        enabled: companionPill.posInitialized
        NumberAnimation {
          duration: Style.duration(320)
          easing.type: Easing.OutCubic
        }
      }

      // Glowing animated companion orb
      Item {
        width: Style.space(42)
        height: Style.space(42)
        anchors.horizontalCenter: parent.horizontalCenter

        Rectangle {
          id: orbHalo
          anchors.centerIn: parent
          width: Style.space(40)
          height: Style.space(40)
          radius: width / 2
          color: root.dotColor()
          opacity: 0.28

          SequentialAnimation on scale {
            running: root.isBusy
            loops: Animation.Infinite
            NumberAnimation { from: 0.92; to: 1.18; duration: 700; easing.type: Easing.InOutSine }
            NumberAnimation { from: 1.18; to: 0.92; duration: 700; easing.type: Easing.InOutSine }
          }
        }

        Rectangle {
          anchors.centerIn: parent
          width: Style.space(28)
          height: Style.space(28)
          radius: width / 2
          gradient: Gradient {
            GradientStop { position: 0.0; color: root.orbTopColor() }
            GradientStop { position: 0.55; color: root.dotColor() }
            GradientStop { position: 1.0; color: root.orbBottomColor() }
          }
          border.width: 1
          border.color: "#e0f2fe"

          Text {
            anchors.centerIn: parent
            textFormat: Text.PlainText
            text: root.barGlyph()
            font.family: "JetBrainsMono Nerd Font"
            font.pixelSize: Style.space(13)
            color: "#0b1120"
          }
        }
      }

      // Compact status pill right under the orb
      Rectangle {
        anchors.horizontalCenter: parent.horizontalCenter
        width: pillContent.implicitWidth + Style.space(24)
        height: pillContent.implicitHeight + Style.space(12)
        radius: Style.space(16)
        color: Commons.Color.popups.background
        border.width: 1
        border.color: root.dotColor()
        opacity: 0.96

        Column {
          id: pillContent
          anchors.centerIn: parent
          spacing: Style.space(6)

          Row {
            spacing: Style.space(8)
            anchors.horizontalCenter: parent.horizontalCenter

            Rectangle {
              width: Style.space(8)
              height: Style.space(8)
              radius: width / 2
              color: root.dotColor()
              anchors.verticalCenter: parent.verticalCenter

              SequentialAnimation on opacity {
                running: root.isBusy
                loops: Animation.Infinite
                NumberAnimation { to: 0.3; duration: 500; easing.type: Easing.InOutSine }
                NumberAnimation { to: 1.0; duration: 500; easing.type: Easing.InOutSine }
              }
            }

            Text {
              textFormat: Text.PlainText
              text: root.stateLabel()
              color: Commons.Color.popups.text
              font.family: Style.font.family
              font.pixelSize: Style.font.caption
              font.bold: true
              anchors.verticalCenter: parent.verticalCenter
            }

            // Permanent Hands-Free "Listening" / "Ouvindo" badge during active tasks.
            Rectangle {
              visible: root.handsFree && !root.recording
              anchors.verticalCenter: parent.verticalCenter
              width: hfBadgeRow.implicitWidth + Style.space(14)
              height: hfBadgeRow.implicitHeight + Style.space(6)
              radius: height / 2
              color: Commons.Color.popups.background
              border.width: 1
              border.color: root.handsFreeBadgeColor()

              Row {
                id: hfBadgeRow
                anchors.centerIn: parent
                spacing: Style.space(5)

                Text {
                  anchors.verticalCenter: parent.verticalCenter
                  textFormat: Text.PlainText
                  text: "\u{F036C}"
                  font.family: "JetBrainsMono Nerd Font"
                  font.pixelSize: Style.space(10)
                  color: root.handsFreeBadgeColor()

                  SequentialAnimation on opacity {
                    running: root.handsFree
                    loops: Animation.Infinite
                    NumberAnimation { to: 0.35; duration: 650; easing.type: Easing.InOutSine }
                    NumberAnimation { to: 1.0; duration: 650; easing.type: Easing.InOutSine }
                  }
                }

                Text {
                  anchors.verticalCenter: parent.verticalCenter
                  textFormat: Text.PlainText
                  text: root.handsFreeBadgeText()
                  color: root.handsFreeBadgeColor()
                  font.family: Style.font.family
                  font.pixelSize: Style.font.caption
                  font.bold: true
                }
              }
            }

            Button {
              visible: root.isBusy && root.agentState !== "confirming"
              bordered: true
              text: root.tr("Stop", "Parar")
              onClicked: root.stopAgent()
            }
          }

          Row {
            visible: root.queueCount > 0
            anchors.horizontalCenter: parent.horizontalCenter
            spacing: Style.space(6)

            Text {
              textFormat: Text.PlainText
              text: root.tr(
                "Up next (+" + root.queueCount + "): " + root.queuePreview,
                "Na fila (+" + root.queueCount + "): " + root.queuePreview
              )
              color: "#34d399"
              font.family: Style.font.family
              font.pixelSize: Style.font.caption
              elide: Text.ElideRight
              width: Math.min(implicitWidth, Style.space(380))
            }
          }

          Row {
            visible: root.agentState === "confirming" && root.pendingApproval !== null
            anchors.horizontalCenter: parent.horizontalCenter
            spacing: Style.space(8)

            Text {
              textFormat: Text.PlainText
              text: root.pendingApproval ? (root.pendingApproval.step_summary || "") : ""
              color: "#f9e2af"
              font.family: Style.font.family
              font.pixelSize: Style.font.caption
              font.bold: true
              anchors.verticalCenter: parent.verticalCenter
            }

            Button {
              bordered: true
              selected: true
              text: root.tr("Allow", "Permitir")
              onClicked: root.replyApproval(true)
            }

            Button {
              bordered: true
              text: root.tr("Deny", "Negar")
              onClicked: root.replyApproval(false)
            }
          }
        }
      }

      // Inline speech / question / done bubble (uses Omarchy theme tokens).
      Rectangle {
        visible: root.inlineNoticeVisible && root.inlineNotice !== ""
        anchors.horizontalCenter: parent.horizontalCenter
        width: Math.min(Style.space(480), noticeRow.implicitWidth + Style.space(26))
        height: noticeRow.implicitHeight + Style.space(14)
        radius: Style.space(18)
        color: Commons.Color.popups.background
        border.width: 1
        border.color: root.expectsReply ? "#f9e2af" : root.modeAccent()
        opacity: 0.96

        Row {
          id: noticeRow
          anchors.centerIn: parent
          spacing: Style.space(10)

          Column {
            spacing: Style.space(2)
            anchors.verticalCenter: parent.verticalCenter

            Text {
              width: Math.min(implicitWidth, Style.space(410))
              textFormat: Text.PlainText
              text: root.inlineNotice
              color: Commons.Color.popups.text
              font.family: Style.font.family
              font.pixelSize: Style.font.body
              wrapMode: Text.WordWrap
              horizontalAlignment: Text.AlignHCenter
            }

            Text {
              visible: root.expectsReply
              width: Math.min(implicitWidth, Style.space(410))
              textFormat: Text.PlainText
              text: root.tr("Reply by voice or text", "Responda falando ou digitando")
              color: "#f9e2af"
              opacity: 0.9
              font.family: Style.font.family
              font.pixelSize: Style.font.caption
              wrapMode: Text.WordWrap
              horizontalAlignment: Text.AlignHCenter
            }
          }

          Button {
            visible: !root.isBusy
            bordered: false
            text: "×"
            onClicked: root.inlineNoticeVisible = false
          }
        }
      }
    }
  }

  // 2. Floating Answer Card (right-side scrollable card for answer-mode replies)
  PanelWindow {
    id: answerPanel
    visible: root.answerCard !== ""
    WlrLayershell.layer: WlrLayer.Overlay
    WlrLayershell.namespace: "omarchy-think-and-do-answer"
    WlrLayershell.keyboardFocus: WlrKeyboardFocus.None
    exclusionMode: ExclusionMode.Ignore
    color: "transparent"

    anchors {
      top: true
      right: true
    }
    margins {
      top: Style.space(72)
      right: Style.space(20)
    }

    implicitWidth: Style.space(340)
    implicitHeight: Math.min(Style.space(460), answerHeaderRow.implicitHeight + answerBodyText.implicitHeight + Style.space(36))

    Rectangle {
      anchors.fill: parent
      radius: Style.space(16)
      color: Commons.Color.popups.background
      border.width: 1
      border.color: root.modeAccent()
      opacity: 0.96

      Column {
        anchors.fill: parent
        anchors.margins: Style.space(14)
        spacing: Style.space(8)

        Row {
          id: answerHeaderRow
          width: parent.width
          spacing: Style.space(8)

          Text {
            width: parent.width - closeAnswerBtn.width - Style.space(8)
            textFormat: Text.PlainText
            text: root.tr("Think and Do · Answer", "Think and Do · Resposta")
            color: root.modeAccent()
            font.family: Style.font.family
            font.pixelSize: Style.font.caption
            font.bold: true
            anchors.verticalCenter: parent.verticalCenter
          }

          Button {
            id: closeAnswerBtn
            bordered: true
            text: root.tr("Close", "Fechar")
            onClicked: root.clearOverlay()
          }
        }

        Flickable {
          width: parent.width
          height: parent.height - answerHeaderRow.height - Style.space(8)
          contentWidth: width
          contentHeight: answerBodyText.implicitHeight
          clip: true

          Text {
            id: answerBodyText
            width: parent.width
            textFormat: Text.PlainText
            text: root.answerCard
            color: Commons.Color.popups.text
            font.family: Style.font.family
            font.pixelSize: Style.font.body
            wrapMode: Text.WordWrap
          }
        }
      }
    }
  }

  // 3. Full-Screen 100% Click-Through Visual Annotations & Second-Cursor Overlay
  PanelWindow {
    id: screenOverlay
    visible: root.hasOverlayItems
    WlrLayershell.layer: WlrLayer.Overlay
    WlrLayershell.namespace: "omarchy-think-and-do-draw"
    WlrLayershell.keyboardFocus: WlrKeyboardFocus.None
    exclusionMode: ExclusionMode.Ignore
    color: "transparent"
    mask: Region {}

    anchors {
      top: true
      bottom: true
      left: true
      right: true
    }

    property real rippleProgress: 1.0

    NumberAnimation {
      id: rippleAnim
      target: screenOverlay
      property: "rippleProgress"
      from: 0.0
      to: 1.0
      duration: 460
      easing.type: Easing.OutCubic
      onRunningChanged: overlayCanvas.requestPaint()
    }

    onRippleProgressChanged: overlayCanvas.requestPaint()

    Canvas {
      id: overlayCanvas
      anchors.fill: parent

      onPaint: {
        var ctx = getContext("2d")
        ctx.clearRect(0, 0, width, height)
        var items = root.drawings || []
        for (var i = 0; i < items.length; i++) {
          var d = items[i]
          var x = Number(d.x || 0) * width
          var y = Number(d.y || 0) * height
          var w = Number(d.w || 0) * width
          var h = Number(d.h || 0) * height
          var x2 = Number(d.x2 || 0) * width
          var y2 = Number(d.y2 || 0) * height
          var r = Number(d.r || 0) * height
          var lbl = d.label || ""
          var accent = (typeof d.color === "string" && /^#[0-9A-Fa-f]{6}$/.test(d.color)) ? d.color : "#38bdf8"

          ctx.save()
          ctx.lineWidth = 2.5
          ctx.strokeStyle = accent
          ctx.fillStyle = "rgba(56, 189, 248, 0.14)"

          if (d.kind === "box" || d.kind === "highlight") {
            ctx.beginPath()
            ctx.roundedRect(x, y, Math.max(8, w), Math.max(8, h), 8, 8)
            ctx.fill()
            ctx.stroke()
            if (lbl !== "") drawTag(ctx, x, Math.max(24, y - 8), lbl, accent)
          } else if (d.kind === "ellipse") {
            ctx.beginPath()
            ctx.ellipse(x, y, Math.max(8, w), Math.max(8, h))
            ctx.fill()
            ctx.stroke()
            if (lbl !== "") drawTag(ctx, x, Math.max(24, y - 8), lbl, accent)
          } else if (d.kind === "circle") {
            ctx.beginPath()
            ctx.arc(x, y, Math.max(10, r), 0, Math.PI * 2)
            ctx.fill()
            ctx.stroke()
            if (lbl !== "") drawTag(ctx, x + Math.max(10, r) + 8, y, lbl, accent)
          } else if (d.kind === "arrow" || d.kind === "line") {
            // Smooth curved quadratic Bezier callout line/arrow
            var mx = (x + x2) / 2
            var my = (y + y2) / 2 - 22
            ctx.beginPath()
            ctx.moveTo(x, y)
            ctx.quadraticCurveTo(mx, my, x2, y2)
            ctx.stroke()
            if (d.kind === "arrow") {
              var ang = Math.atan2(y2 - my, x2 - mx)
              var head = 12
              ctx.beginPath()
              ctx.moveTo(x2, y2)
              ctx.lineTo(x2 - head * Math.cos(ang - 0.42), y2 - head * Math.sin(ang - 0.42))
              ctx.lineTo(x2 - head * Math.cos(ang + 0.42), y2 - head * Math.sin(ang + 0.42))
              ctx.closePath()
              ctx.fillStyle = accent
              ctx.fill()
            }
            if (lbl !== "") drawTag(ctx, x, y - 8, lbl, accent)
          } else if (d.kind === "step") {
            ctx.beginPath()
            ctx.arc(x, y, 14, 0, Math.PI * 2)
            ctx.fillStyle = "#0284c7"
            ctx.fill()
            ctx.strokeStyle = "#e0f2fe"
            ctx.stroke()
            ctx.fillStyle = "#ffffff"
            ctx.font = "bold 13px sans-serif"
            ctx.textAlign = "center"
            ctx.textBaseline = "middle"
            ctx.fillText(String(d.step_num || d.step || 1), x, y)
            if (lbl !== "") drawTag(ctx, x + 20, y + 4, lbl, accent)
          } else if (d.kind === "label" || d.kind === "card" || d.kind === "point") {
            if (d.kind === "point") {
              ctx.beginPath()
              ctx.arc(x, y, 8, 0, Math.PI * 2)
              ctx.fillStyle = accent
              ctx.fill()
            }
            if (lbl !== "") drawTag(ctx, x + 12, y - 4, lbl, accent)
          }
          ctx.restore()
        }

        // Live second cursor + click ripple ring
        var cur = root.activeCursor
        if (cur) {
          var cx = Number(cur.x || 0) * width
          var cy = Number(cur.y || 0) * height
          ctx.save()
          if (screenOverlay.rippleProgress < 0.99) {
            var rr = 8 + screenOverlay.rippleProgress * 26
            ctx.beginPath()
            ctx.arc(cx, cy, rr, 0, Math.PI * 2)
            ctx.strokeStyle = "rgba(56, 189, 248, " + (1.0 - screenOverlay.rippleProgress).toFixed(2) + ")"
            ctx.lineWidth = 2.5
            ctx.stroke()
          }
          // High-contrast pointer arrow for screen guidance and action preview
          ctx.beginPath()
          ctx.moveTo(cx, cy)
          ctx.lineTo(cx + 4, cy + 20)
          ctx.lineTo(cx + 10, cy + 14)
          ctx.lineTo(cx + 18, cy + 12)
          ctx.closePath()
          ctx.fillStyle = "#0f172a"
          ctx.fill()
          ctx.lineWidth = 2
          ctx.strokeStyle = "#38bdf8"
          ctx.stroke()
          ctx.restore()
        }
      }

      function drawTag(ctx, x, y, text, accent) {
        ctx.save()
        ctx.font = "bold 12px sans-serif"
        var padX = 8
        var tw = ctx.measureText(text).width
        var bw = tw + padX * 2
        var bh = 22
        var bx = Math.max(8, Math.min(width - bw - 8, x))
        var by = Math.max(8, Math.min(height - bh - 8, y - bh))
        ctx.fillStyle = "rgba(15, 23, 42, 0.92)"
        ctx.strokeStyle = accent || "#38bdf8"
        ctx.lineWidth = 1.5
        ctx.beginPath()
        ctx.roundedRect(bx, by, bw, bh, 8, 8)
        ctx.fill()
        ctx.stroke()
        ctx.fillStyle = "#f8fafc"
        ctx.textAlign = "left"
        ctx.textBaseline = "middle"
        ctx.fillText(text, bx + padX, by + bh / 2)
        ctx.restore()
      }
    }
  }
}
