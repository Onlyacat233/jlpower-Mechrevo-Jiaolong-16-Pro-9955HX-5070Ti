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
    <signal name="ProfileChanged">
      <arg type="s" name="json"/>
    </signal>
    <signal name="MuxChangePending">
      <arg type="s" name="current"/>
      <arg type="s" name="wanted"/>
    </signal>
  </interface>
</node>"""
