"""D-Bus 接口定义（daemon 与客户端共用，避免两处写不一致）。"""

BUS_NAME = "org.jlpower"
OBJ_PATH = "/org/jlpower"
IFACE = "org.jlpower.Control"

XML = f"""<node>
  <interface name="{IFACE}">
    <method name="SetProfile">
      <arg type="s" direction="in"  name="name"/>
      <arg type="s" direction="out" name="json"/>
    </method>
    <method name="ApplyAuto">
      <arg type="s" direction="out" name="json"/>
    </method>
    <method name="Restore">
      <arg type="s" direction="out" name="json"/>
    </method>
    <method name="GetStatus">
      <arg type="s" direction="out" name="json"/>
    </method>
    <method name="GetMux">
      <arg type="s" direction="out" name="mux"/>
    </method>
    <method name="SetMux">
      <arg type="s" direction="in"  name="mode"/>
      <arg type="s" direction="out" name="json"/>
    </method>
    <method name="RestoreMux">
      <arg type="s" direction="out" name="json"/>
    </method>
    <method name="SetFan">
      <arg type="s" direction="in"  name="value"/>
      <arg type="s" direction="out" name="json"/>
    </method>
    <method name="GetFan">
      <arg type="s" direction="out" name="json"/>
    </method>
    <method name="Reapply">
      <arg type="s" direction="out" name="json"/>
    </method>
    <method name="MuxSnapshot">
      <arg type="s" direction="out" name="json"/>
    </method>
    <method name="MuxDiff">
      <arg type="s" direction="out" name="json"/>
    </method>
    <method name="Reload">
      <arg type="s" direction="out" name="json"/>
    </method>
    <method name="SetKbd">
      <arg type="s" direction="in"  name="spec"/>
      <arg type="s" direction="out" name="json"/>
    </method>
    <method name="SetBatteryLimit">
      <arg type="i" direction="in"  name="pct"/>
      <arg type="s" direction="out" name="json"/>
    </method>
    <method name="SetAuxSwitch">
      <arg type="s" direction="in"  name="spec"/>
      <arg type="s" direction="out" name="json"/>
    </method>
    <method name="GetSmuCo">
      <arg type="s" direction="out" name="json"/>
    </method>
    <method name="SetCurveShaper">
      <arg type="s" direction="in"  name="spec"/>
      <arg type="s" direction="out" name="json"/>
    </method>
    <method name="SetEcUnlock">
      <arg type="s" direction="in"  name="spec"/>
      <arg type="s" direction="out" name="json"/>
    </method>
    <signal name="ProfileChanged">
      <arg type="s" name="json"/>
    </signal>
    <signal name="MuxChangePending">
      <arg type="s" name="current"/>
      <arg type="s" name="wanted"/>
    </signal>
  </interface>
</node>"""

PPD_BUS_NAME = "org.freedesktop.UPower.PowerProfiles"
PPD_OBJ_PATH = "/org/freedesktop/UPower/PowerProfiles"
PPD_IFACE = "org.freedesktop.UPower.PowerProfiles"

PPD_LEGACY_BUS_NAME = "net.hadess.PowerProfiles"
PPD_LEGACY_OBJ_PATH = "/net/hadess/PowerProfiles"
PPD_LEGACY_IFACE = "net.hadess.PowerProfiles"


def ppd_xml(iface_name: str = PPD_IFACE) -> str:
    return f"""<node>
  <interface name="{iface_name}">
    <method name="HoldProfile">
      <arg type="s" direction="in" name="profile"/>
      <arg type="s" direction="in" name="reason"/>
      <arg type="s" direction="in" name="application_id"/>
      <arg type="u" direction="out" name="cookie"/>
    </method>
    <method name="ReleaseProfile">
      <arg type="u" direction="in" name="cookie"/>
    </method>
    <method name="SetActionEnabled">
      <arg type="s" direction="in" name="action"/>
      <arg type="b" direction="in" name="enabled"/>
    </method>
    <signal name="ProfileReleased">
      <arg type="u" name="cookie"/>
    </signal>
    <property name="ActiveProfile" type="s" access="readwrite"/>
    <property name="PerformanceInhibited" type="s" access="read"/>
    <property name="PerformanceDegraded" type="s" access="read"/>
    <property name="Profiles" type="aa{{sv}}" access="read"/>
    <property name="Actions" type="as" access="read"/>
    <property name="ActiveProfileHolds" type="aa{{sv}}" access="read"/>
    <property name="Version" type="s" access="read"/>
    <property name="BatteryAware" type="b" access="readwrite"/>
  </interface>
</node>"""
