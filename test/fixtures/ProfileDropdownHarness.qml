import QtQuick
import QtQuick.Window
import QtTest as Test
import Quickshell

ShellRoot {
  id: root
  property var profiles: Array.from({length: 12}, (_, i) => ({
    value: "mode-" + i, label: i === 9 ? "Headset microphone" : "Playback " + i
  }))
  property var writes: []
  property int disconnects: 0

  Test.TestCase { id: input; when: false; optional: true }
  Window {
    id: win
    width: 380; height: 300; visible: true
    BluetoothDeviceRow {
      id: row
      anchors.bottom: parent.bottom
      width: parent.width; height: implicitHeight
      rowIndex: 0; sectionName: "connected"; isDiscovered: false
      dev: ({address: "00:11:22:33:44:55", name: "Headphones", connected: true})
      controller: ({
        bar: {foreground: "white", urgent: "red", fontFamily: "sans-serif", position: "top"},
        selectedFill: "gray", hoverFill: "transparent", audioPreferences: {}, cursorActive: false,
        audioProfileState: () => ({activeProfile: "mode-11", profiles: root.profiles}),
        audioProfileActionAvailable: () => root.profiles.length > 1,
        deviceDisplayName: dev => dev.name, deviceFor: row => row.dev,
        pendingAction: () => "", deviceActionFailure: () => null, recoveryAction: () => "",
        connectionCancellationPending: () => false, bluetoothAudioSink: () => null,
        bluetoothAudioSource: () => null, audioUseActionAvailable: () => false,
        disconnectDevice: () => root.disconnects++,
        setAudioProfile: (address, mode) => root.writes.push(address + "/" + mode),
        closeAudioProfileMenus: () => {}, restorePanelFocus: () => {}
      })
    }
  }

  function expect(condition, message) {
    if (!condition) throw new Error(message)
  }
  function currentOptionVisible(list) {
    var option = list.currentItem
    return option && option.y >= list.contentY && option.y + option.height <= list.contentY + list.height
  }
  function exercise() {
    var menu = input.findChild(row, "audioDropdownPopup")
    var trigger = menu.parent
    var list = input.findChild(menu.contentItem, "audioDropdownOptions")
    var search = input.findChild(menu.contentItem, "audioDropdownSearch")
    var scrollbar = input.findChild(menu.contentItem, "audioDropdownScrollBar")
    input.mouseClick(trigger)
    input.tryVerify(() => menu.opened && search.activeFocus)
    expect(root.disconnects === 0, "Opening the picker also clicked Disconnect")
    expect(row.controller.audioProfileMenuOpen && list.currentIndex === 11 && list.contentY > 0,
      "Opening the menu should reveal the active profile and give the menu the panel keys")
    expect(scrollbar.visible, "Long profile lists should scroll")
    var corner = menu.contentItem.mapToItem(win.contentItem, 0, 0)
    expect(corner.x >= 0 && corner.y >= 0 && corner.x + menu.contentItem.width <= win.width
      && corner.y + menu.contentItem.height <= trigger.mapToItem(win.contentItem, 0, 0).y,
      "The menu should fit above a trigger at the bottom of the window")

    for (var handoff of [false, true]) {
      for (var ch of "play") input.keyClick(ch)
      input.tryVerify(() => list.count === 11 && list.currentIndex === 10 && currentOptionVisible(list),
        1000, "Filtering should keep the selected result visible")
      if (handoff) {
        list.positionViewAtBeginning()
        expect(!currentOptionVisible(list), "Scrolling can move the selected result out of view")
        input.keyClick(Qt.Key_Down)
        expect(list.activeFocus && currentOptionVisible(list), "Down should focus the visible selected result")
      }
      input.keyClick(Qt.Key_Return)
      expect(!menu.visible && root.writes.join() === row.dev.address + "/mode-11",
        "Enter should apply the visible selected result once")
      root.writes = []
      row.toggleProfileMenu()
      input.tryVerify(() => menu.opened && search.activeFocus)
    }

    for (var ch of "mic head") input.keyClick(ch)
    input.tryVerify(() => list.count === 1)
    expect(!scrollbar.visible, "A single search result should use the whole row")
    input.keyClick(Qt.Key_Down)
    input.keyClick(Qt.Key_Return)
    expect(!menu.visible && root.writes.join() === row.dev.address + "/mode-9",
      "Enter should apply the filtered profile to this device once")

    row.toggleProfileMenu()
    input.tryVerify(() => menu.opened && search.activeFocus)
    expect(search.text === "" && list.count === 12, "Reopening should clear the filter")
    input.keyClick("z")
    input.tryVerify(() => list.count === 0)
    input.keyClick(Qt.Key_Return)
    expect(menu.visible && root.writes.length === 1, "An empty search should leave the profile unchanged")
    input.keyClick(Qt.Key_Escape)
    expect(!menu.visible && !row.controller.audioProfileMenuOpen, "Escape should return the panel keys")

    root.profiles = root.profiles.slice(0, 3)
    row.toggleProfileMenu()
    input.tryVerify(() => menu.opened && list.activeFocus)
    expect(!search.visible && !scrollbar.visible, "Short profile lists should show only the options")
    var option = list.itemAtIndex(1)
    input.mouseMove(option)
    input.tryVerify(() => option.hot)
    input.mouseClick(option)
    expect(!menu.visible && root.writes.length === 2 && root.writes[1] === row.dev.address + "/mode-1",
      "Clicking a profile should apply it once")
    row.toggleProfileMenu()
    input.tryVerify(() => menu.opened)
    input.mouseClick(win.contentItem, 2, 2)
    expect(!menu.visible && root.writes.length === 2, "Clicking outside should dismiss without applying a profile")
    expect(root.disconnects === 0, "Opening or using the picker also clicked the device row")
  }
  Timer {
    interval: 100; running: true
    onTriggered: {
      try {
        root.exercise()
        console.info("PASS: Bluetooth profile dropdown")
        Qt.quit()
      } catch (error) {
        console.error(error, error.stack)
        Qt.exit(1)
      }
    }
  }
}
