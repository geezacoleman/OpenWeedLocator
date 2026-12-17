# OWL release notes

What changed in each release, newest first. The OWL app shows the entry for a
release before you install it.

## 3.30.3

The OWL now remembers its settings when it is switched off. There is also a
security fix. Install it on every OWL before you use it.

- Sensitivity, detection thresholds, AI classes and crop buffer come back as you left them. Before, a restart put them back.
- Output distance, actuation length, actuation time and delay are kept too. Set them once more after this update.
- Output distance is how far the outputs are behind the camera. It now starts at 0 cm, not 30, and the OWL asks for it until you set it.
- If you built your own OWL and never set the distance, check it under Outputs. One already in your settings file stays.
- Reset to default also clears the distance and the actuation times. Changing profile does not.
- The warning that outputs switch late is gone. An output stays on for as long as the weed is in view.
- Detection still starts switched off. Turn it on with the switch, the app or the dashboard.
- A profile no longer shows as unsaved only because the OWL's own network or GPS settings were stored with it.

### Security and privacy

- Fixed: after some saved changes, such as calibrating white balance, the OWL showed its pairing key to anyone on the same network.
- With that key someone on the network could restart, erase or change the passwords of the OWL.
- The update removes the key from saved profiles. The pairing with your phone stays as it is.
- If people you do not trust were on that network, use Erase everything (it removes recordings too) and set the OWL up again for a new key.

## 3.30.2

OWLs built by Noktura now show the picture the right way up and with truer
colours, without any set-up.

- OWLs built by Noktura: the Auto rotation setting turns the picture 180 degrees. A rotation you chose yourself stays.
- After updating one of these OWLs, check that output 1 is on the left of the live picture and on the left of your machine.
- If you swapped your output wiring to suit an upside-down picture, swap it back, or set Rotate to 0 under Camera.
- OWLs built by Noktura: automatic white balance now suits the lens, so pictures no longer turn red or purple. Locked colours stay as they are.
- To use the new automatic colours after locking them, set White balance to Auto under Camera.
- Start detection and All outputs on no longer say they worked when the OWL refused. They give the reason.
- A new OWL says to finish setup in the app before using detection.

### Security and privacy

None.

## 3.30.1

- White balance: hold plain white paper in front of the camera and press Calibrate. The OWL measures the paper and locks the colour.
- With no paper in view it locks the automatic setting, as before, and says so.
- AI models: class names can be added before or after the model, and a newer Hailo file replaces the old one. Adding and deleting models from the dashboard works again.
- If the camera drops out, the OWL restarts it within a second or two. After 15 seconds without a camera the OWL restarts itself.
- OWLs built by Noktura run Hailo-8L versions of AI models. A Hailo-8 version is refused: upload a Hailo-8L version.
- New names on the screens: Spraying is now Detection, Blanket spray is All outputs on, and a nozzle is an output. The buttons do the same as before.

### Security and privacy

None.

## 3.30.0

This release tightens the security of the OWL. Nothing changes in how you
spray or record.

- Each OWL set up with the app has its own setup password: on the card in the box, or shown when you arm a self-built OWL. Keep it.
- The app shows these notes before an update, and can show a log of security events.
- New in the app's maintenance page: turn SSH off or on, and erase everything before you sell or return an OWL.
- Units sold by Noktura install operating system security updates when they start. The OWL starts as usual and does not wait for them.

### Security and privacy

- Maintenance actions always need the OWL to be paired with the app.
- Units sold by Noktura install only releases signed by Noktura, and do not go back to an older release.
- Units sold by Noktura use 2.4 GHz Wi-Fi only, with Bluetooth off.
- A phone on the OWL hotspot reaches the OWL and nothing else on your network.
- The assistant is off unless you turn it on in the settings file.
- A rig can ask every OWL to log in to its controller. This is off unless you turn it on.
- Erase everything removes recordings, saved Wi-Fi networks, the Noktura link, the logs and SSH keys from the OWL.
