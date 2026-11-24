# ZedBoard Rev D OLED (bank 13). Bit order matches build.tcl and oled.c.
# Pin mapping: Digilent/digilent-xdc, Zedboard-Master.xdc.
set_property -dict {PACKAGE_PIN U10  IOSTANDARD LVCMOS33} [get_ports {oled[0]}]
set_property -dict {PACKAGE_PIN U9   IOSTANDARD LVCMOS33} [get_ports {oled[1]}]
set_property -dict {PACKAGE_PIN AB12 IOSTANDARD LVCMOS33} [get_ports {oled[2]}]
set_property -dict {PACKAGE_PIN AA12 IOSTANDARD LVCMOS33} [get_ports {oled[3]}]
set_property -dict {PACKAGE_PIN U11  IOSTANDARD LVCMOS33} [get_ports {oled[4]}]
set_property -dict {PACKAGE_PIN U12  IOSTANDARD LVCMOS33} [get_ports {oled[5]}]
