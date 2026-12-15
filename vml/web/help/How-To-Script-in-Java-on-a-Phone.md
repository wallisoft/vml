# How To Script in Java on a Phone

## Introduction

Lua is the language that runs everywhere. In the phone app (Android) a script can also be Java: the app reads it as it is, with no build, so your app can use anything of Android's without waiting for the engine to learn it.

## A script in Java

Give the script `Interpreter=java`:

~~~
@Script Battery
Interpreter=java
<<JAVA
import android.os.BatteryManager;
BatteryManager b = (BatteryManager) context.getSystemService("batterymanager");
return b.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY) + "%";
JAVA
~~~

and call it like any other: `local charge = Vml("RunScript", "Battery")`, or name it as a handler (`OnClick=Battery`).

It is given:

- `args`: what it was called with, a `String[]`
- `activity`: the app's `Activity`
- `context`: the app's `Context`

and what it returns goes back as text.

## What to know

- It is read by BeanShell, a line at a time: Java's statements, methods and imports, and any class of Android's by name. It can't declare new classes; an interface made on the spot (a `Runnable`, a listener) is fine. Write generics without the angle brackets (`List l = new ArrayList();`).
- What one Java script declares (a method, a variable) the next can use, as with Lua.
- It runs off the screen's thread. Anything that touches the screen goes through `activity.runOnUiThread(...)`.
- A mistake is reported in the page's console, with its line, and the script returns "".
- Only on a phone: on a computer and in a browser the script does nothing, and says so in the log. Keep what must work everywhere in Lua.
- A permission Android wants (the camera, contacts) still has to be in the app: the script can't add one.
- Java scripts are the ones inside your app. Don't fetch one as the app runs: it has the whole of the app's reach, and Google Play doesn't allow code of that kind to be downloaded.
