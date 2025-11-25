import os
import logging
from flask import Flask, render_template, request, jsonify, g
import joblib
from datetime import datetime, timedelta
import threading
import time
import pandas as pd
from functools import wraps 
import google.generativeai as genai  # thư viện hỗ trợ xử lý AI 
import firebase_admin
from firebase_admin import credentials, auth, db

# Cấu hình logging
logging.basicConfig(level=logging.DEBUG, format='%(asctime)s - %(levelname)s - %(message)s')

#Cấu hình API AI
genai.configure(api_key="AIzaSyCDJ0cBeDcS7704GhzzwkkCDsDzAr6on4o")


app = Flask(__name__)

#  CẤU HÌNH FIREBASE 
SHARED_DEVICE_ID = "esp32_01"

try:
    cred = credentials.Certificate("serviceAccountKey.json")
    firebase_admin.initialize_app(cred, {
        'databaseURL': 'https://esp32-a12b7-default-rtdb.firebaseio.com'   
    })
    logging.info("Đã kết nối Firebase Admin SDK thành công")
except FileNotFoundError:
    logging.error("!!! Không tìm thấy file 'serviceAccountKey.json'.")
except ValueError:
     logging.warning("Firebase app đã được khởi tạo")
     pass


feature_columns = ["Temparature", "Humidity", "Moisture", "SoilType", "CropType"]

# DECORATOR LOGIN 
def login_required(f):
    @wraps(f)
    def wrap(*args, **kwargs):
        auth_header = request.headers.get('Authorization')
        if not auth_header:
            return jsonify({'error': 'Missing authorization header'}), 401
        try:
            id_token = auth_header.split(' ').pop()
            decoded_token = auth.verify_id_token(id_token)
            g.uid = decoded_token['uid']
        except Exception as e:
            return jsonify({'error': 'Invalid or expired token'}), 401
        return f(*args, **kwargs)
    return wrap

# CÁC HÀM PHỤ TRỢ 

def send_to_firebase(path, data):
    try:
        db.reference(path).set(data)
        logging.info(f"Đã gửi {data} tới {path}")
        return True
    except Exception as e:
        logging.error(f"Lỗi gửi Firebase: {e}")
        return False

def check_schedules():
    while True:
        try:
            # Lấy lịch từ root /schedules
            schedules_ref = db.reference('/schedules')
            all_schedules = schedules_ref.get()
            
            if not all_schedules:
                time.sleep(10)
                continue

            now = datetime.now()
            
            for user_id, user_schedules in all_schedules.items():
                for schedule_id, schedule in user_schedules.items():
                    if schedule.get('executed', False): continue
                        
                    scheduled_time = datetime.fromisoformat(schedule['scheduled_time'])
                    off_time = datetime.fromisoformat(schedule['off_time'])

                    # Đường dẫn relay theo cấu trúc mới
                    relay_path = f'/devices/{user_id}/relaycontrol'

                    if now >= scheduled_time and now < off_time:
                        current_state = db.reference(relay_path).get()
                        if current_state != 'ON':
                            send_to_firebase(relay_path, 'ON')
                    
                    elif now >= off_time:
                        success = send_to_firebase(relay_path, 'OFF')
                        if success:
                            db.reference(f'/schedules/{user_id}/{schedule_id}/executed').set(True)
                            if schedule.get('repeat_daily', False):
                                new_start = scheduled_time + timedelta(days=1)
                                new_end = off_time + timedelta(days=1)
                                db.reference(f'/schedules/{user_id}').push({
                                    'scheduled_time': new_start.isoformat(),
                                    'off_time': new_end.isoformat(),
                                    'executed': False,
                                    'repeat_daily': True
                                })
        except Exception as e:
            logging.error(f"Lỗi check_schedules: {e}")
        time.sleep(10)

def check_auto_mode():
    while True:
        try:
            #  Lấy danh sách thiết bị từ 'devices' thay vì 'device_config' cũ
            devices_ref = db.reference('devices')
            all_devices = devices_ref.get()

            if not all_devices:
                time.sleep(10)
                continue
            
            for user_id, device_data in all_devices.items():
                # Lấy config và status từ cấu trúc mới
                config = device_data.get('config', {})
                status = device_data.get('status', {})

                # Kiểm tra auto_en
                auto_en = config.get('auto_en', False)
                if auto_en is not True: # Firebase lưu boolean true/false
                    continue

                # Lấy độ ẩm đất
                try:
                    soil_moisture = float(status.get('soilmoisture', 0))
                except:
                    continue

                relay_path = f'/devices/{user_id}/relaycontrol'
                pump_state = db.reference(relay_path).get() or 'OFF'
                
                soil_min = float(config.get('soil_min', 40.0))
                soil_max = float(config.get('soil_max', 60.0))

                if soil_moisture < soil_min and pump_state != 'ON':
                    send_to_firebase(relay_path, 'ON')
                    logging.info(f"Auto ON: Đất khô ({soil_moisture}%)")
                elif soil_moisture >= soil_max and pump_state != 'OFF':
                    send_to_firebase(relay_path, 'OFF')
                    logging.info(f"Auto OFF: Đất ẩm ({soil_moisture}%)")

        except Exception as e:
            logging.error(f"Lỗi check_auto_mode: {e}")
        time.sleep(10)

# LUU LICH SU DU LIEU 


last_saved_record = None
last_saved_time = datetime.min 

def save_history_data():
    global last_saved_record, last_saved_time
    
    while True:
        try:
            # 1. Lấy dữ liệu hiện tại từ status
            status_path = f'devices/{SHARED_DEVICE_ID}/status'
            current_data = db.reference(status_path).get()
            
            if current_data:
                # Chuẩn bị bản ghi mới
                new_record = {
                    'timestamp': datetime.now().isoformat(),
                    'temperature': float(current_data.get('temperature', 0)),
                    'humidity': float(current_data.get('hum', 0)),
                    'soilmoisture': float(current_data.get('soilmoisture', 0))
                }

                # 2. LOGIC KIỂM TRA SỰ THAY ĐỔI
                should_save = False
                
                if last_saved_record is None:
                    should_save = True # Lưu lần đầu tiên
                else:
                    # Tính độ lệch (Delta)
                    diff_temp = abs(new_record['temperature'] - last_saved_record['temperature'])
                    diff_hum = abs(new_record['humidity'] - last_saved_record['humidity'])
                    diff_soil = abs(new_record['soilmoisture'] - last_saved_record['soilmoisture'])
                    
                    # Ngưỡng thay đổi: Nhiệt > 0.5 độ, Ẩm > 1% thì mới lưu
                    if diff_temp >= 0.5 or diff_hum >= 1.0 or diff_soil >= 1.0:
                        should_save = True
                        logging.info(f"Phát hiện thay đổi: T({diff_temp}), H({diff_hum}), S({diff_soil})")

                    # Heartbeat: Nếu quá 60 phút chưa lưu gì (do môi trường ổn định), thì lưu bắt buộc 1 cái
                    time_since_last = datetime.now() - last_saved_time
                    if time_since_last > timedelta(minutes=60):
                        should_save = True
                        logging.info("Lưu định kỳ (Heartbeat 60p)")

                # 3. THỰC HIỆN LƯU VÀ DỌN DẸP
                if should_save:
                    # Lưu vào Firebase
                    db.reference(f'sensor_history/{SHARED_DEVICE_ID}').push(new_record)
                    
                    # Cập nhật biến nhớ
                    last_saved_record = new_record
                    last_saved_time = datetime.now()
                    
                    # --- DỌN DẸP DỮ LIỆU CŨ (RETENTION POLICY) ---
                    # Xóa dữ liệu cũ hơn 1 ngày (24h)
                    try:
                        cutoff_time = (datetime.now() - timedelta(days=1)).isoformat()
                        history_ref = db.reference(f'sensor_history/{SHARED_DEVICE_ID}')
                        
                        # Tìm các node có timestamp nhỏ hơn cutoff_time
                        old_records = history_ref.order_by_child('timestamp').end_at(cutoff_time).get()
                        
                        if old_records:
                            for key in old_records:
                                history_ref.child(key).delete()
                            logging.info(f"Đã xóa {len(old_records)} bản ghi cũ hơn 24h.")
                    except Exception as e_clean:
                        logging.error(f"Lỗi khi dọn dẹp: {e_clean}")

            else:
                logging.warning("Không lấy được dữ liệu status để lưu lịch sử.")

        except Exception as e:
            logging.error(f"Lỗi quy trình lưu lịch sử: {e}")
            
        # Kiểm tra mỗi 10 giây (nhưng chỉ lưu khi có biến động)
        time.sleep(10)


# --- 5. CÁC ROUTE ---

@app.route('/login')
def login_page():
    return render_template('auth.html')

@app.route('/')
def index_page():
    return render_template('index.html') 

@app.route('/sensor_data')
@login_required
def sensor_data():
    user_id = SHARED_DEVICE_ID 
    try:
        # Lấy từ devices/{id}/status
        data = db.reference(f'devices/{user_id}/status').get()
        if data:
            return jsonify({
                "temperature": data.get('temperature', 0),
                "humidity": data.get('hum', 0),
                "soilmoisture": data.get('soilmoisture', 0)
            })
        return jsonify({"temperature": 0, "humidity": 0, "soilmoisture": 0})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/control', methods=['POST'])
@login_required
def control():
    user_id = SHARED_DEVICE_ID
    feed = request.form['feed']
    value = request.form['value']

    # ĐIỀU KHIỂN BƠM
    if feed == 'relaycontrol':
        send_to_firebase(f'devices/{user_id}/relaycontrol', value)
    
    # ĐIỀU KHIỂN ĐÈN
    if feed == 'lightcontrol':
        send_to_firebase(f'devices/{user_id}/lightcontrol', value)
    
    # ĐIỀU KHIỂN TỰ ĐỘNG S
    if feed == 'autoenable':
        bool_value = True if value == 'ON' else False
        send_to_firebase(f'devices/{user_id}/config/auto_en', bool_value)

    return jsonify({'success': True})

@app.route('/pump_state')
@login_required
def pump_state():
    user_id = SHARED_DEVICE_ID
    state = db.reference(f'devices/{user_id}/relaycontrol').get() or 'OFF'
    return jsonify({'state': state})

@app.route('/light_state')
@login_required
def light_state():
    user_id = SHARED_DEVICE_ID
    state = db.reference(f'devices/{user_id}/lightcontrol').get() or 'OFF'
    return jsonify({'state': state})

@app.route('/auto_state')
@login_required
def auto_state():
    user_id = SHARED_DEVICE_ID
    state = db.reference(f'devices/{user_id}/config/auto_en').get()
    # Frontend cần ON/OFF, Database lưu true/false
    return jsonify({'state': 'ON' if state is True else 'OFF'})

@app.route('/update_soil_target', methods=['POST'])
@login_required
def update_soil_target():
    user_id = SHARED_DEVICE_ID
    db.reference(f'devices/{user_id}/config').update({
        'soil_min': float(request.form.get('soil_min')),
        'soil_max': float(request.form.get('soil_max'))
    })
    return jsonify({'success': True})

@app.route('/check_connection')
@login_required
def check_connection():
    user_id = SHARED_DEVICE_ID
    try:
        # [ĐÃ SỬA] Ping vào devices/{id}/status/temperature
        path = f'devices/{user_id}/status/temperature'
        value = db.reference(path).get()
        return jsonify({'status': 'connected', 'message': f'OK: {value}'})
    except Exception as e:
        return jsonify({'status': 'disconnected', 'message': str(e)})


# --- Thay thế hàm schedule trong app.py ---

@app.route('/schedule', methods=['POST'])
@login_required
def schedule():
    user_id = SHARED_DEVICE_ID
    try:
        print("Nhận yêu cầu lập lịch:", request.form)

        start_str = request.form['scheduled_time']
        end_str = request.form['off_time']
        
        start = None
        end = None

        # 1. Cố gắng chuyển đổi ngày giờ (Thử nhiều định dạng)
        try:
            # Định dạng phổ biến của input datetime-local: "2025-11-19T11:15"
            start = datetime.strptime(start_str, '%Y-%m-%dT%H:%M')
            end = datetime.strptime(end_str, '%Y-%m-%dT%H:%M')
        except ValueError:
            try:
                # Thử định dạng chuẩn ISO (có thể có giây): "2025-11-19T11:15:00"
                start = datetime.fromisoformat(start_str)
                end = datetime.fromisoformat(end_str)
            except Exception as e:
                print(f"Lỗi định dạng ngày: {e}")
                return jsonify({'error': 'Định dạng ngày tháng không hợp lệ'})

        # 2. Kiểm tra logic thời gian
        if end <= start:
            return jsonify({'error': 'Thời gian tắt phải sau thời gian bật'})
        
        # 3. Lưu vào Firebase (Logic này giờ chỉ viết 1 lần duy nhất ở đây)
        new_schedule = {
            'scheduled_time': start.isoformat(),
            'off_time': end.isoformat(),
            'executed': False,
            'repeat_daily': request.form.get('repeat_daily') == 'on'
        }
        
        db.reference(f'schedules/{user_id}').push(new_schedule)
        print("Đã lưu lịch thành công vào DB:", new_schedule)
        
        return jsonify({'success': True})

    except Exception as e:
        print("Lỗi Server (Schedule):", str(e))
        return jsonify({'error': str(e)})
        
@app.route('/schedules')
@login_required
def get_schedules():
    user_id = SHARED_DEVICE_ID
    data = db.reference(f'schedules/{user_id}').get() or {}
    active = [{'id': k, **v} for k, v in data.items() if not v.get('executed')]
    return jsonify(sorted(active, key=lambda x: x['scheduled_time']))

@app.route('/delete_schedule/<string:id>', methods=['DELETE'])
@login_required
def delete_schedule(id):
    db.reference(f'schedules/{SHARED_DEVICE_ID}/{id}').delete()
    return jsonify({'success': True})

# LUU LICH SU DATA
@app.route('/sensor_history', methods=['GET'])
@login_required
def sensor_history():
    user_id = SHARED_DEVICE_ID
    # Lấy tham số limit (mặc định 20 điểm dữ liệu cuối cùng)
    limit = int(request.args.get('per_page', 20))
    
    try:
        history_ref = db.reference(f'sensor_history/{user_id}')
        # Lấy N bản ghi cuối cùng
        snapshot = history_ref.order_by_key().limit_to_last(limit).get()
        
        data_list = []
        if snapshot:
            # Chuyển đổi từ Dict sang List
            for key, val in snapshot.items():
                data_list.append(val)
                
            # Sắp xếp theo thời gian (Mới nhất nằm cuối để biểu đồ vẽ đúng chiều)
            data_list.sort(key=lambda x: x['timestamp'])
            
        return jsonify({'data': data_list, 'total': len(data_list)})
        
    except Exception as e:
        logging.error(f"Lỗi lấy lịch sử: {str(e)}")
        return jsonify({'data': [], 'error': str(e)})



@app.route('/update_thresholds', methods=['POST'])
@login_required
def update_thresholds():
    user_id = SHARED_DEVICE_ID
    try:
        data = request.get_json()
        # Lưu thẳng vào config
        db.reference(f'devices/{user_id}/config').update(data)
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 400

# ROUTE XU LY AI 
@app.route('/ask_ai', methods=['POST'])
@login_required
def ask_ai():
    try:
        user_question = request.json.get('question')
        user_id = SHARED_DEVICE_ID
        
        status = db.reference(f'devices/{user_id}/status').get()
        temp = status.get('temperature', 'N/A')
        hum = status.get('hum', 'N/A')
        soil = status.get('soilmoisture', 'N/A')
        
        prompt = f"""
        Bạn là một chuyên gia nông nghiệp thông minh.
        Dữ liệu cảm biến hiện tại từ vườn:
        - Nhiệt độ: {temp}°C
        - Độ ẩm không khí: {hum}%
        - Độ ẩm đất: {soil}%
        
        Người dùng hỏi: "{user_question}"
        
        Hãy trả lời ngắn gọn, thân thiện và đưa ra lời khuyên dựa trên số liệu trên. 
        Nếu đất khô (<40%) hãy nhắc tưới.
        """
        # Gọi Gemini
        model = genai.GenerativeModel('gemini-2.0-flash')
        response = model.generate_content(prompt)
        
        return jsonify({'answer': response.text})
        
    except Exception as e:
        return jsonify({'answer': f"Lỗi AI: {str(e)}"})

if __name__ == '__main__':
    # Khởi chạy các thread nền
    threading.Thread(target=check_schedules, daemon=True).start()
    threading.Thread(target=check_auto_mode, daemon=True).start()

    threading.Thread(target=save_history_data, daemon=True).start()
    logging.info("Server starting...")
    app.run(debug=True, host='0.0.0.0', port=5000)