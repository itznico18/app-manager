# App Manager

App Manager reads Windows' uninstall registry entries and shows installed apps in a searchable list. It checks the current-user and machine registry locations in both 32-bit and 64-bit views, removes duplicate entries, and sorts apps by name.

Search filters by app name, publisher, or version as you type. The registry scan runs in the background and adds apps as it finds them. The list refreshes every two seconds while browsing; refresh pauses while an app's details or uninstall confirmation are open.

Selecting an app opens its details. The menu uses Fenn's native compact list; the selected app's detail and confirmation views show its icon loaded from Windows' registered `DisplayIcon` path, converted to PNG, and cached. If no usable icon is available, they show an app-window fallback.

**Uninstall** opens one confirmation. Confirming launches the app's registered Windows uninstaller, including the normal MSI uninstall action when applicable. App Manager does not delete application files itself. Windows or the uninstaller may show its own administrator prompt.
