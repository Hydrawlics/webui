; Drawing Area Outline
; Origin: Bottom-left (0, 0)
; Size: 227.3mm x 127.9mm
G90 ; Absolute positioning

G0 Z0.150000 ; Move to safe height
G0 X0.000000 Y0.000000 Z0.150000 ; Bottom-left corner
G1 Z0.050000 F3000 ; Lower to drawing height
G1 X0.227300 Y0.000000 F1500 ; Bottom edge
G1 X0.227300 Y0.127900 F1500 ; Right edge
G1 X0.000000 Y0.127900 F1500 ; Top edge
G1 X0.000000 Y0.000000 F1500 ; Left edge back to origin
G0 Z0.150000 ; Raise to safe height

; End of outline
